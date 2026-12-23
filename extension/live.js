// Recharge l'extension sans fermer la session. Alt+F2, « lg », Entrée, puis coller :
//   import('file:///home/<toi>/dev/MegaWhisper/extension/live.js').then(m => m.reload())
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

export async function reload() {
    const ext = Main.extensionManager.lookup('whisper-dictation@stelwey');
    // GNOME garde en mémoire un fichier déjà lu : on lui en donne une copie, dans un
    // dossier au nom neuf (effacé par le système à la fin de la session)
    const copy = Gio.File.new_for_path(
        `${GLib.get_user_runtime_dir()}/megawhisper-${GLib.get_monotonic_time()}`);
    copy.get_child('icons').make_directory_with_parents(null);
    for (const name of ['extension.js', 'icons/arc-symbolic.svg']) {
        ext.dir.resolve_relative_path(name).copy(
            copy.resolve_relative_path(name), Gio.FileCopyFlags.NONE, null, null);
    }
    // le nouveau code est lu AVANT de retirer l'ancien : une erreur ne casse rien
    const code = await import(copy.get_child('extension.js').get_uri());
    const fresh = new code.default({...ext.metadata, dir: ext.dir, path: ext.path});
    ext.stateObj.disable();
    // GNOME se servira du nouveau code aussi après un verrouillage d'écran
    ext.stateObj = fresh;
    fresh.enable();
    return 'MegaWhisper rechargé';
}
