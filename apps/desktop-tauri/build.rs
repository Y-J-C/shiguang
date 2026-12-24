fn main() {
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "runtime_handshake",
            "get_autostart",
            "set_autostart",
            "retry_engine",
            "restart_engine",
            "set_capture_exclusion",
            "set_data_dir",
            "detect_local_assistants",
            "install_local_assistant",
            "restore_local_assistant",
        ]),
    ))
    .expect("could not build desktop configuration");
}
