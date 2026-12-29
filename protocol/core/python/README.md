# Python 绑定（C1 T5）

生成物：`vade_protocol.py`（UniFFI 0.32.2 生成），加载同目录的 `libvade_protocol.so`。

使用已提交的 Python 绑定时，只需编译运行库。Rust 1.89 或更高版本可构建 Linux x86-64 运行库。
在 `protocol/core` 下运行 `cargo build --locked --release --features uniffi-runtime --lib`，
再将 `target/release/libvade_protocol.so` 复制到 `python/`。该路径不编译绑定生成工具。

重新生成绑定时使用稳定版 Rust 1.91 或更高版本。`uniffi` 保留生成器和运行库，兼容现有客户端构建脚本。

```bash
cd protocol/core
CARGO_PROFILE_DEV_DEBUG=0 cargo build --locked --features uniffi -j 1 --lib --bin uniffi-bindgen
./target/debug/uniffi-bindgen generate --library target/debug/libvade_protocol.so \
  --language python --out-dir python
cp target/debug/libvade_protocol.so python/
PYTHONPATH=python python3 -c "import vade_protocol as v; print(v.version(), v.protocol_version())"
```

注意：
- 本机 5GB 内存，必须 `-j 1` + `CARGO_PROFILE_DEV_DEBUG=0`，否则 `uniffi_bindgen` 会被 OOM 杀掉。
- `.so` 不入库（见 `.gitignore`），只提交生成的 `.py`。
- wheel 打包未做（C4 再处理）。
