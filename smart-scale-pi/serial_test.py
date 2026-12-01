import serial

PORT = "/dev/ttyAMA5"
BAUD = 115200

ser = serial.Serial(
    port=PORT,
    baudrate=BAUD,
    timeout=1
)

print(f"Listening on {PORT} @ {BAUD} baud...")

while True:
    raw = ser.readline()

    if not raw:
        continue

    line = raw.decode("utf-8", errors="ignore").strip()

    if not line:
        continue

    print(f"RX: {line}")

    if line.startswith("WEIGHT,"):
        try:
            parts = line.split(",")

            weight = float(parts[1])
            status = parts[2]

            if status == "STABLE":
                print("-------------------------")
                print(f"Stable weight: {weight:.1f} g")
                print("Trigger camera here")
                print("-------------------------")

        except (IndexError, ValueError):
            print(f"Invalid WEIGHT packet: {line}")
