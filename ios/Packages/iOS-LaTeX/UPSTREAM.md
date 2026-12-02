# iOS-LaTeX Light

The Rust workspace, Swift display list decoder and CoreText renderer, KaTeX fonts, and licenses come from [iOS-LaTeX](https://github.com/weiguanght/iOS-LaTeX/tree/a6bc41fce094ad81553860be709d6a7f2e4ff602) at commit `a6bc41fce094ad81553860be709d6a7f2e4ff602`. The native layout core is based on RaTeX 0.1.16. The Xcode build uses Cargo.lock and disables default features to select Light.

Xcode builds the Light static library from source for arm64 devices and the simulator architectures. Device builds use the supported `aarch64-apple-ios` target and the same arm64 ABI as the rest of the app. The build rejects Rust's experimental `arm64e-apple-ios` target: its unauthenticated Darwin TLS resolver call caused a pointer-authentication crash on iOS 16.5.1. Library architecture checks prevent accidentally linking stale or mismatched slices. Local FFI and simulator tests cover repeated layout, invalid-input recovery, and per-thread errors; hardware verification is still required. [Build script](../../../scripts/build-ios-latex.sh) · [License texts and font notices](iOSLaTeXNotices/)

The Swift renderer is compiled into the app target and loads the bundled `Fonts` folder. The app's Markdown adapter preserves the original TeX for selection and copying.
