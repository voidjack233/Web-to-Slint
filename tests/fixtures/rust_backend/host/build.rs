use std::{env, path::PathBuf};

fn main() {
    slint_build::compile("host.slint").unwrap();
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    for mode in ["source", "bundle", "ops_source", "ops_bundle", "reducer_source", "reducer_bundle", "sem_source", "sem_bundle", "cap_env", "num_backend", "num_frontend_source", "num_frontend_bundle", "float_collections_source", "float_collections_bundle", "num_integration_source", "num_integration_bundle", "num_cap", "env_apis_source", "env_apis_bundle", "app_integration_source", "app_integration_bundle"] {
        let dependencies = slint_build::compile_with_output_path(
            format!("{mode}/ui.slint"),
            out.join(format!("{mode}.rs")),
            slint_build::CompilerConfiguration::new().with_debug_info(true),
        )
        .unwrap();
        for dependency in dependencies {
            println!("cargo:rerun-if-changed={}", dependency.display());
        }
    }
}
