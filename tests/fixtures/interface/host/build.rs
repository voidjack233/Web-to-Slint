fn main() {
    println!("cargo:rerun-if-env-changed=W2S_INTERFACE_SLINT");
    let path = std::env::var("W2S_INTERFACE_SLINT")
        .expect("W2S_INTERFACE_SLINT must point to the generated app.slint");
    println!("cargo:rerun-if-changed={path}");
    let cfg = slint_build::CompilerConfiguration::new().with_debug_info(true);
    slint_build::compile_with_config(path, cfg)
        .expect("failed to compile generated Slint interface");
}
