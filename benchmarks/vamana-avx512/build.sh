#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
root=$(git -C "$here" rev-parse --show-toplevel)
work=$(realpath -m -- "${1:-$here/work}")
mkdir -p "$work/bin"
exec 9<"$work"
flock -n 9 || { echo "The benchmark workspace is busy." >&2; exit 1; }
cd "$root"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$work/target}"
export CARGO_PROFILE_RELEASE_WITH_DEBUG_DEBUG="${CARGO_PROFILE_RELEASE_WITH_DEBUG_DEBUG:-line-tables-only}"
cargo build --locked --profile release-with-debug --no-default-features \
    --features vamana-avx512-bench -p lance --bin vamana-avx512-bench -j "${CARGO_BUILD_JOBS:-2}"
install -m 755 "$CARGO_TARGET_DIR/release-with-debug/vamana-avx512-bench" "$work/bin/vamana-driver.tmp"
strip --strip-debug "$work/bin/vamana-driver.tmp"
mv "$work/bin/vamana-driver.tmp" "$work/bin/vamana-driver"
python3 - "$work" <<'PY'
import hashlib, json, os, pathlib, subprocess, sys
work=pathlib.Path(sys.argv[1])
def command(*args): return subprocess.check_output(args,text=True).strip()
def digest(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1<<20),b''): h.update(chunk)
    return h.hexdigest()
details=dict(index='IVF_VAMANA_FLAT', pr_base='95d9dfcaac0b003a2c047ea89db308d676b11dbc', commit=command('git','rev-parse','HEAD'), rustc=command('rustc','-Vv'),
    cargo=command('cargo','-V'), profile='release-with-debug', driver_sha256=digest(work/'bin/vamana-driver'),
    cargo_lock_sha256=digest('Cargo.lock'), rustflags=os.environ.get('RUSTFLAGS',''), debug_info=os.environ['CARGO_PROFILE_RELEASE_WITH_DEBUG_DEBUG'],
    diff_sha256=hashlib.sha256(subprocess.check_output(['git','diff','HEAD','--','rust','Cargo.lock','.cargo'])).hexdigest())
out=work/'bin/vamana-build.json.tmp'
out.write_text(json.dumps(details,indent=2)+'\n')
out.replace(work/'bin/vamana-build.json')
PY
echo "Built $work/bin/vamana-driver"
