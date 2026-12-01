"""Flash a verified 4 MB SmartCharge layout, with explicit NVS replacement."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

from verify_builds import ROOT, verify

FLASH_SIZE = 0x400000
NVS_OFFSET = 0x9000
NVS_SIZE = 0x4000
PARTITION_OFFSET = 0x8000
APP_OFFSET = 0x10000


def check_board(tool):
    result = subprocess.run(tool + ["flash_id"], capture_output=True, text=True)
    print(result.stdout, end="", flush=True)
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="", flush=True)
    if result.returncode != 0 or "Detected flash size: 4MB" not in result.stdout:
        raise SystemExit("Could not verify a connected ESP32 with 4 MB flash")


def require_installed_layout(tool, build):
    expected = (build / "partition_table/partition-table.bin").read_bytes()
    with tempfile.TemporaryDirectory(prefix="smartcharge-layout-") as directory:
        readback = Path(directory) / "partition-table.bin"
        subprocess.run(tool + ["read_flash", hex(PARTITION_OFFSET), hex(len(expected)),
                               str(readback)], check=True)
        if readback.read_bytes() != expected:
            raise SystemExit("Partition layout differs. Use the full firmware flash with backup.")


def backup_flash(tool, path, offset, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(tool + ["read_flash", hex(offset), hex(size), str(path)], check=True)
    if path.stat().st_size != size:
        raise SystemExit("Flash backup is incomplete")
    print(f"Backup saved: {path}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--nvs", type=Path)
    parser.add_argument("--backup", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--quick", action="store_true", help="Write the factory app only")
    mode.add_argument("--nvs-only", action="store_true", help="Back up and replace NVS only")
    args = parser.parse_args()

    if args.quick and (args.nvs or args.backup):
        parser.error("--quick writes the app only and takes neither --nvs nor --backup")
    if args.nvs_only and not args.nvs:
        parser.error("--nvs-only requires --nvs")
    if not args.quick and not args.backup:
        parser.error("--backup is required except for --quick")
    if args.nvs and (not args.nvs.is_file() or args.nvs.stat().st_size != NVS_SIZE):
        parser.error("--nvs must be an existing 16 KiB SmartCharge NVS image")
    if args.backup and args.backup.exists():
        parser.error("--backup must be a new file")

    verify()
    build = ROOT / "build-smartcharge"
    tool = [sys.executable, "-m", "esptool", "--chip", "esp32", "--port", args.port]
    check_board(tool)
    if args.quick or args.nvs_only:
        require_installed_layout(tool, build)

    app = [hex(APP_OFFSET), str(build / "smartcharge.bin")]
    if args.quick:
        images = app
    elif args.nvs_only:
        backup_flash(tool, args.backup, NVS_OFFSET, NVS_SIZE)
        images = [hex(NVS_OFFSET), str(args.nvs)]
    else:
        backup_flash(tool, args.backup, 0, FLASH_SIZE)
        images = ["0x1000", str(build / "bootloader/bootloader.bin"),
                  hex(PARTITION_OFFSET), str(build / "partition_table/partition-table.bin")]
        if args.nvs:
            images += [hex(NVS_OFFSET), str(args.nvs)]
        images += app

    print(f"Flashing SmartCharge on {args.port} ...", flush=True)
    subprocess.run(tool + ["--baud", "460800", "write_flash", "--flash_mode", "dio",
                           "--flash_freq", "40m", "--flash_size", "4MB"] + images, check=True)
    print(f"Flash completed successfully on {args.port}.", flush=True)


if __name__ == "__main__":
    main()
