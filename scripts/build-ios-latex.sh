#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
manifest="$root/ios/Packages/iOS-LaTeX/Native/Cargo.toml"
target_dir="$root/build/ios-latex/rust"
lib_dir="${DERIVED_FILE_DIR:?Set by Xcode}"

# Validate all slices before building any of them. Rust's tier-3 arm64e target
# currently emits an unauthenticated BLR for Darwin's signed TLV resolver;
# removing our own TLS would still leave std's HashMap/panic/destructor TLS.
# Keep Swift/C/C++ and Rust on the same supported arm64 ABI on real devices.
archs=()
targets=()
for arch in ${ARCHS:?Set by Xcode}; do
    case "${PLATFORM_NAME:?Set by Xcode}/$arch" in
        iphoneos/arm64) target=aarch64-apple-ios ;;
        iphoneos/arm64e)
            echo "error: Rust arm64e TLS is not compatible with this iOS-LaTeX build. Build the whole app with ARCHS=arm64." >&2
            exit 1
            ;;
        iphonesimulator/arm64) target=aarch64-apple-ios-sim ;;
        iphonesimulator/x86_64) target=x86_64-apple-ios ;;
        *) echo "error: iOS-LaTeX does not support $PLATFORM_NAME/$arch." >&2; exit 1 ;;
    esac
    archs+=("$arch")
    targets+=("$target")
done

cargo="$(command -v cargo || true)"
if [ -z "$cargo" ]; then
    cargo="${CARGO_HOME:-$HOME/.cargo}/bin/cargo"
fi
if [ ! -x "$cargo" ]; then
    echo "error: Install Rust with rustup to build iOS-LaTeX Light." >&2
    exit 1
fi

libs=()
for index in "${!targets[@]}"; do
    target="${targets[$index]}"
    arch="${archs[$index]}"
    CARGO_TARGET_DIR="$target_dir" "$cargo" build --manifest-path "$manifest" \
        --locked --release --no-default-features --target "$target" -p ios-latex
    lib="$target_dir/$target/release/libios_latex.a"
    actual_archs="$(xcrun lipo -archs "$lib")"
    if [ "$actual_archs" != "$arch" ]; then
        echo "error: Expected an $arch iOS-LaTeX library, found $actual_archs." >&2
        exit 1
    fi
    libs+=("$lib")
done

mkdir -p "$lib_dir"
xcrun lipo -create "${libs[@]}" -output "$lib_dir/libios_latex.a.new"
mv -f "$lib_dir/libios_latex.a.new" "$lib_dir/libios_latex.a"
