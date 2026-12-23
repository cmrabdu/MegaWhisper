import St from 'gi://St';
import Clutter from 'gi://Clutter';
import GObject from 'gi://GObject';
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

// dossier de l'outil ; MEGAWHISPER_DIR le remplace (tests)
const APPDIR = GLib.getenv('MEGAWHISPER_DIR') ||
    GLib.get_home_dir() + '/.local/share/whisper-dictation';
const SCRIPT = APPDIR + '/dictate.sh';
const CONFIG = APPDIR + '/config.json';
const PIDFILE = APPDIR + '/recording.pid';
const STATEFILE = APPDIR + '/state';
const WAVFILE = APPDIR + '/recording.wav';

const MIC_ICON = 'audio-input-microphone-symbolic';
const STOP_ICON = 'media-playback-stop-symbolic';

// arc fin fourni avec l'extension : ne dépend pas du thème d'icônes
const ARC_ICON = GLib.path_get_dirname(GLib.filename_from_uri(import.meta.url)[0]) +
    '/icons/arc-symbolic.svg';

// état -> [icône, couleur]
const STATE_MAP = {
    idle:         [MIC_ICON,                  ''],
    recording:    ['media-record-symbolic',   'color:#e01b24;'],
    transcribing: [ARC_ICON,                  ''],
    rewriting:    [ARC_ICON,                  ''],
    done:         ['object-select-symbolic',  'color:#2ec27e;'],
    error:        ['dialog-error-symbolic',   'color:#e01b24;'],
};

const BUSY = ['transcribing', 'rewriting'];

const FLASH_MS = 1500;            // durée d'affichage de done/error
const STALE_MS = 10 * 60 * 1000;   // traitement plus vieux : le cœur a planté
const TICK_MS = 100;              // niveau du micro pendant l'enregistrement
const PID_CHECK_MS = 1000;        // surveillance d'arecord
const WAV_HEADER = 44;
const WAV_CHUNK = 3200;           // 100 ms en S16_LE, 16 kHz, mono
const DB_MIN = -50;               // silence d'une pièce
const DB_MAX = -22;               // voix soutenue

Gio._promisify(Gio.File.prototype, 'read_async');
Gio._promisify(Gio.FileInputStream.prototype, 'query_info_async');
Gio._promisify(Gio.InputStream.prototype, 'read_bytes_async');

function readConfig() {
    try {
        const [ok, bytes] = GLib.file_get_contents(CONFIG);
        if (!ok)
            return null;
        return JSON.parse(new TextDecoder().decode(bytes));
    } catch (e) {
        return null;
    }
}

// -> {state, mtime} ; mtime en ms, 0 si le fichier est absent
function readState() {
    try {
        const file = Gio.File.new_for_path(STATEFILE);
        const mtime = file.query_info('time::modified,time::modified-usec',
            Gio.FileQueryInfoFlags.NONE, null)
            .get_modification_date_time().to_unix_usec() / 1000;
        const [, bytes] = file.load_contents(null);
        const state = new TextDecoder().decode(bytes).trim();
        return {state: state in STATE_MAP ? state : 'idle', mtime};
    } catch (e) {
        return {state: 'idle', mtime: 0};
    }
}

// Vrai si arecord tourne encore (même contrôle que _is_arecord dans dictate.py :
// un pid recyclé par un autre programme ne compte pas).
function isRecorderAlive() {
    try {
        const decoder = new TextDecoder();
        const pid = parseInt(decoder.decode(GLib.file_get_contents(PIDFILE)[1]));
        const [, cmdline] = GLib.file_get_contents(`/proc/${pid}/cmdline`);
        return decoder.decode(cmdline).includes('arecord');
    } catch (e) {
        return false;
    }
}

// Niveau de la voix (0..1) sur les ~100 dernières ms du WAV en cours d'écriture.
async function readLevel(cancellable) {
    const prio = GLib.PRIORITY_DEFAULT;
    const stream = await Gio.File.new_for_path(WAVFILE).read_async(prio, cancellable);
    try {
        const info = await stream.query_info_async('standard::size', prio, cancellable);
        // aligné sur un échantillon de 2 octets, sans l'en-tête
        const end = info.get_size() - info.get_size() % 2;
        const start = Math.max(WAV_HEADER, end - WAV_CHUNK);
        if (end <= start)
            return 0;
        stream.seek(start, GLib.SeekType.SET, null);
        const bytes = await stream.read_bytes_async(end - start, prio, cancellable);
        const data = bytes.toArray();
        const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
        const n = Math.floor(data.byteLength / 2);
        let sum = 0;
        for (let i = 0; i < n; i++)
            sum += view.getInt16(i * 2, true) ** 2;
        const rms = n ? Math.sqrt(sum / n) / 32768 : 0;
        const db = 20 * Math.log10(Math.max(rms, 1e-5));
        return Math.min(1, Math.max(0, (db - DB_MIN) / (DB_MAX - DB_MIN)));
    } finally {
        stream.close_async(GLib.PRIORITY_DEFAULT, null, null);
    }
}

function runScript(...args) {
    try {
        const proc = Gio.Subprocess.new(
            [SCRIPT, ...args],
            Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE
        );
        proc.wait_async(null, null);
    } catch (e) {
        logError(e, 'whisper-dictation: échec lancement script');
    }
}

// nom unique : permet à live.js de recharger ce fichier sans fermer la session
const Indicator = GObject.registerClass({
    GTypeName: `WhisperIndicator_${GLib.get_monotonic_time()}`,
},
class WhisperIndicator extends PanelMenu.Button {
    _init() {
        super._init(0.0, 'Whisper Dictation');

        this._panelIcon = new St.Icon({
            icon_name: MIC_ICON,
            style_class: 'system-status-icon',
        });
        this.add_child(this._panelIcon);

        this._panelIcon.set_pivot_point(0.5, 0.5);

        this._modeItems = {};
        this._shown = null;       // état affiché
        this._lastMtime = null;   // dernière écriture de `state` prise en compte
        this._expiryId = 0;       // retour au repos (done/error, traitement périmé)
        this._tickId = 0;         // suivi de l'enregistrement
        this._cancellable = null; // lecture du WAV en cours

        this._buildMenu();
        this._refreshMode();
        this._refreshState();

        this._monitors = [
            this._watch(STATEFILE, () => this._refreshState()),
            this._watch(CONFIG, () => this._refreshMode()),
        ];
        // une transition ne démarre que sur un acteur visible : on relance à l'affichage
        this._panelIcon.connect('notify::mapped', () => {
            if (this._panelIcon.mapped)
                this._animate();
        });
        St.Settings.get().connectObject('notify::enable-animations',
            () => this._animate(), this);
    }

    // Les fichiers sont remplacés par rename : le type d'événement importe peu, on relit.
    _watch(path, callback) {
        const monitor = Gio.File.new_for_path(path).monitor_file(
            Gio.FileMonitorFlags.WATCH_MOVES, null);
        monitor.set_rate_limit(100);
        monitor.connect('changed', callback);
        return monitor;
    }

    _buildMenu() {
        this._toggleItem = new PopupMenu.PopupImageMenuItem(
            'Démarrer la dictée', MIC_ICON);
        this._toggleItem.connect('activate', () => runScript('toggle'));
        this.menu.addMenuItem(this._toggleItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem('Mode'));

        const cfg = readConfig();
        if (cfg && cfg.modes) {
            for (const [key, mode] of Object.entries(cfg.modes)) {
                const item = new PopupMenu.PopupImageMenuItem(
                    mode.label || key, mode.icon || MIC_ICON);
                item.connect('activate', () => runScript('mode', key));
                this._modeItems[key] = item;
                this.menu.addMenuItem(item);
            }
        }
    }

    // coche du mode courant
    _refreshMode() {
        const cfg = readConfig();
        if (!cfg)
            return;
        for (const [key, item] of Object.entries(this._modeItems)) {
            item.setOrnament(key === cfg.current_mode
                ? PopupMenu.Ornament.CHECK
                : PopupMenu.Ornament.NONE);
        }
    }

    _refreshState() {
        const {state, mtime} = readState();
        if (mtime === this._lastMtime)
            return;  // un rename produit plusieurs événements
        const loading = this._lastMtime === null;
        this._lastMtime = mtime;
        this._clearExpiry();

        let shown = state;
        if (state === 'done' || state === 'error') {
            if (loading)
                shown = 'idle';  // résultat d'une dictée déjà ancienne
            else
                this._expireIn(FLASH_MS);
        } else if (state === 'transcribing' || state === 'rewriting') {
            const left = STALE_MS - (Date.now() - mtime);
            if (left <= 0)
                shown = 'idle';
            else
                this._expireIn(Math.min(left, STALE_MS));
        } else if (state === 'recording' && !isRecorderAlive()) {
            shown = 'idle';
        }
        this._show(shown);
    }

    _expireIn(ms) {
        this._expiryId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._expiryId = 0;
            this._show('idle');
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearExpiry() {
        if (this._expiryId) {
            GLib.source_remove(this._expiryId);
            this._expiryId = 0;
        }
    }

    _show(state) {
        if (state === this._shown)
            return;
        const wasBusy = BUSY.includes(this._shown);
        this._shown = state;
        if (wasBusy && BUSY.includes(state))
            return;  // même arc pour les deux étapes : il tourne sans à-coup
        const [icon, style] = STATE_MAP[state];
        this._panelIcon.set_gicon(Gio.icon_new_for_string(icon));
        this._panelIcon.set_style(style);

        const recording = state === 'recording';
        this._toggleItem.label.text = recording
            ? 'Arrêter et transcrire'
            : 'Démarrer la dictée';
        this._toggleItem.setIcon(recording ? STOP_ICON : MIC_ICON);

        this._animate();
    }

    // Repart d'une icône neutre puis lance l'animation de l'état affiché.
    _animate() {
        this._stopAnimation();
        const animated = St.Settings.get().enable_animations;

        if (this._shown === 'recording')
            this._startTick(animated);
        if (!animated || !this._panelIcon.mapped)
            return;

        if (BUSY.includes(this._shown)) {
            this._panelIcon.ease({
                rotation_angle_z: 360,
                duration: 1000,
                mode: Clutter.AnimationMode.LINEAR,
                repeatCount: -1,
            });
        } else if (this._shown === 'done') {
            this._panelIcon.set_scale(0.6, 0.6);
            this._panelIcon.ease({
                scale_x: 1,
                scale_y: 1,
                duration: 350,
                mode: Clutter.AnimationMode.EASE_OUT_BACK,
            });
        }
    }

    _stopAnimation() {
        if (this._tickId) {
            GLib.source_remove(this._tickId);
            this._tickId = 0;
        }
        this._cancellable?.cancel();
        this._cancellable = null;
        this._panelIcon.remove_all_transitions();
        this._panelIcon.rotation_angle_z = 0;
        this._panelIcon.set_scale(1, 1);
        this._panelIcon.opacity = 255;
    }

    // Pendant l'enregistrement : niveau de la voix, et arecord toujours vivant ?
    // Animations coupées : seule la surveillance d'arecord reste, une fois par seconde.
    _startTick(animated) {
        const period = animated ? TICK_MS : PID_CHECK_MS;
        let elapsed = 0;
        let misses = 0;
        this._level = 0;
        this._tickId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, period, () => {
            elapsed += period;
            if (elapsed >= PID_CHECK_MS) {
                elapsed = 0;
                // arecord s'arrête un peu avant « transcribing » : on attend
                // trois absences de suite avant de conclure à un plantage
                misses = isRecorderAlive() ? 0 : misses + 1;
                if (misses >= 3) {
                    this._tickId = 0;
                    this._show('idle');
                    return GLib.SOURCE_REMOVE;
                }
            }
            if (animated && !this._cancellable)
                this._updateLevel();
            return GLib.SOURCE_CONTINUE;
        });
    }

    async _updateLevel() {
        const cancellable = new Gio.Cancellable();
        this._cancellable = cancellable;
        let level = 0;
        try {
            level = await readLevel(cancellable);
        } catch (e) {
            // WAV absent ou lecture annulée : niveau nul
        }
        // changement d'état ou destruction pendant la lecture
        if (this._cancellable !== cancellable)
            return;
        this._cancellable = null;

        // monte vite, redescend doucement
        this._level += (level - this._level) * (level > this._level ? 0.6 : 0.25);
        const scale = 0.9 + 0.35 * this._level;
        this._panelIcon.ease({
            scale_x: scale,
            scale_y: scale,
            opacity: Math.round(150 + 105 * this._level),
            duration: TICK_MS + 40,
            mode: Clutter.AnimationMode.LINEAR,
        });
    }

    _onDestroy() {
        for (const monitor of this._monitors)
            monitor.cancel();
        this._monitors = [];
        St.Settings.get().disconnectObject(this);
        this._clearExpiry();
        this._stopAnimation();
        super._onDestroy();
    }
});

export default class WhisperDictationExtension extends Extension {
    enable() {
        this._indicator = new Indicator();
        Main.panel.addToStatusArea(this.uuid, this._indicator);
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }
}
