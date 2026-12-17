"""
Serial Feeder (Hardware-in-the-Loop) — Dynamic Gas Mixtures -> ESP32-S3 TinyML

Mengambil data uji (30% segmen waktu terakhir, 1 Hz) dari dataset asli:
  - ethylene_CO.txt
  - ethylene_methane.txt
lalu menginjekkannya baris demi baris via USB Serial (COM) ke ESP32-S3.

Contoh pemakaian:
  python serial_feeder.py --port COM4 --samples 180 --interval 0.25
  python serial_feeder.py --port COM4 --source co --samples 120 --interval 0.5
"""

import argparse
import os
import time
import serial

DATA_DIR = r"E:\IOT 12 A ETS\gas+sensor+array+under+dynamic+gas+mixtures"
ACTIVE_IDX = [0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
CLASS_NAMES = [
    "Clean Air",
    "Ethylene",
    "Methane",
    "CO",
    "Ethylene + CO",
    "Ethylene + Methane",
]


def iter_test_samples_1hz(filename: str, is_co_file: bool, max_samples: int, step_sec: int = 10, data_dir=DATA_DIR):
    """Ambil sampel 1 Hz dari 30% bagian akhir file (holdout test) dengan stride step_sec."""
    if max_samples <= 0:
        return
    path = os.path.join(data_dir, filename)
    total_bytes = os.path.getsize(path)
    # Mulai baca kira-kira dari 72% file (lewat batas split 70% + gap)
    start_offset = int(total_bytes * 0.72)

    buf = []
    sec_idx = 0
    yielded = 0

    with open(path, "r") as f:
        f.seek(start_offset)
        f.readline()  # buang baris terpotong
        for line in f:
            parts = line.split()
            if len(parts) != 19:
                continue
            vals = [float(v) for v in parts]
            buf.append(vals)

            if len(buf) == 100:
                sec_idx += 1
                if sec_idx % step_sec == 0:
                    g1 = buf[-1][1]
                    eth = buf[-1][2]
                    if g1 == 0.0 and eth == 0.0:
                        lbl = 0
                    elif g1 == 0.0 and eth > 0.0:
                        lbl = 1
                    elif g1 > 0.0 and eth == 0.0:
                        lbl = 3 if is_co_file else 2
                    else:
                        lbl = 4 if is_co_file else 5

                    # Rata-ratakan 100 baris lalu ambil 15 channel aktif
                    means = [sum(row[3 + k] for row in buf) / 100.0 for k in ACTIVE_IDX]
                    yield lbl, means
                    yielded += 1
                    if yielded >= max_samples:
                        return
                buf.clear()


def wait_ack(ser: serial.Serial, prefix: str, timeout: float = 3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        raw = ser.readline()
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace").strip()
        if text.startswith(prefix) or text.startswith("ERR,"):
            return text
    return None


def main():
    parser = argparse.ArgumentParser(description="Serial Feeder Dataset Dynamic Gas ke ESP32-S3")
    parser.add_argument("--interactive", action="store_true", help="Choose a board and dataset interactively")
    parser.add_argument("--port", help="Port COM ESP32, misal COM4")
    parser.add_argument("--baud", type=int, default=115200, help="Baudrate (default 115200)")
    parser.add_argument("--source", choices=["both", "co", "methane"], default="both")
    parser.add_argument("--samples", type=int, default=180, help="Total sampel yang diinjek (default 180)")
    parser.add_argument("--interval", type=float, default=0.3, help="Jeda antar injeksi dalam detik")
    parser.add_argument("--run-name", default="DynamicGas SerialFeed", help="Nama run di dashboard")
    parser.add_argument("--data-dir", default=DATA_DIR, help="Directory containing the gas dataset text files")
    args = parser.parse_args()
    if args.interactive:
        from serial.tools import list_ports
        print("Close the serial monitor. The ESP32 must be running the E-nose firmware.")
        for port in list_ports.comports():
            print(f"  {port.device}  {port.description}")
        args.port = args.port or input("ESP32 COM port (e.g. COM17): ").strip()
        folder = input(f"Gas dataset folder [Enter for {args.data_dir}]: ").strip().strip('"')
        args.data_dir = folder or args.data_dir
        print(f"Open Monitoring > Reporting and look for {args.run_name}.")
    if not args.port:
        parser.error("Specify --port or use the interactive launcher.")
    filenames = {"co": "ethylene_CO.txt", "methane": "ethylene_methane.txt"}
    for source, filename in filenames.items():
        if args.source in ("both", source) and not os.path.isfile(os.path.join(args.data_dir, filename)):
            parser.error(f"Missing {filename} in {args.data_dir}. Choose the folder containing the dataset.")

    samples = []
    if args.source == "both":
        half = args.samples // 2
        samples.extend(iter_test_samples_1hz("ethylene_CO.txt", True, half, step_sec=15, data_dir=args.data_dir))
        samples.extend(iter_test_samples_1hz("ethylene_methane.txt", False, args.samples - len(samples), step_sec=15, data_dir=args.data_dir))
    elif args.source == "co":
        samples.extend(iter_test_samples_1hz("ethylene_CO.txt", True, args.samples, step_sec=15, data_dir=args.data_dir))
    else:
        samples.extend(iter_test_samples_1hz("ethylene_methane.txt", False, args.samples, step_sec=15, data_dir=args.data_dir))

    if not samples:
        parser.error("The dataset yielded no test samples.")
    print(f"[FEEDER] Siap mengirim {len(samples)} sampel test ke {args.port} @ {args.baud} bps")

    with serial.Serial(args.port, args.baud, timeout=0.5) as ser:
        time.sleep(0.5)
        ser.reset_input_buffer()

        ser.write(f"START:{args.run_name}\n".encode("utf-8"))
        ack = wait_ack(ser, "ACK,START", timeout=60.0)
        if ack != "ACK,START":
            raise SystemExit(f"Run could not start: {ack or 'board timed out'}")

        sent = 0
        correct = 0

        for idx, (lbl, feat) in enumerate(samples, start=1):
            feat_str = ",".join(f"{v:.2f}" for v in feat)
            cmd = f"SAMPLE,{lbl},{feat_str}\n"
            ser.write(cmd.encode("utf-8"))

            resp = wait_ack(ser, "ACK,", timeout=3.0)
            sent += 1
            if resp and resp.startswith("ACK,"):
                parts = resp.split(",")
                if len(parts) >= 6:
                    pred_idx = int(parts[3])
                    conf = float(parts[4])
                    inf_us = float(parts[5])
                    if pred_idx == lbl:
                        correct += 1
                    mark = "OK" if pred_idx == lbl else "MISS"
                    print(
                        f"[{idx:03d}/{len(samples)}] actual={CLASS_NAMES[lbl]:18s} "
                        f"pred={CLASS_NAMES[pred_idx]:18s} ({conf*100:5.1f}%) "
                        f"inf={inf_us:4.0f}us [{mark}]"
                    )
            else:
                print(f"[{idx:03d}/{len(samples)}] sent (no ACK: {resp})")

            time.sleep(args.interval)

        ser.write(b"STOP\n")
        stop_ack = wait_ack(ser, "ACK,STOP", timeout=5.0)
        print(f"\n[SELESAI] {stop_ack or 'STOP sent'} | Akurasi lokal: {correct}/{sent} ({correct/max(sent,1)*100:.1f}%)")


if __name__ == "__main__":
    main()
