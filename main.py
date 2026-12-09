from spark_frames import SparkFrames

if __name__ == "__main__":
    frames = SparkFrames.load()
    print(f"Loaded SPARK frames v{frames.frames_version} "
          f"(spec {frames.spec_version}) for {frames.device_info.get('manufacturer')} "
          f"{frames.device_info.get('deviceType')}")
    print(f"{len(frames.frames)} frames available\n")

    # Example: command SPARK with CAN id 5 to spin at 1500 RPM.
    msg = frames.build(
        "VELOCITY_SETPOINT",
        device_id=5,
        values={"SETPOINT": 1500.0, "PID_SLOT": 0},
    )
    print("VELOCITY_SETPOINT ->", msg)

    # Round-trip check.
    decoded = frames.decode("VELOCITY_SETPOINT", msg.data)
    print("decoded SETPOINT:", decoded["SETPOINT"])

    # Convert to a python-can message (if python-can is installed) so it can be
    # sent over a dedicated CAN bus:
    #
    #     import can
    #     bus = can.Bus(interface="socketcan", channel="can0")
    #     bus.send(msg.to_can_message())
    #
    # or in one step:
    #
    #     frames.send(bus, "VELOCITY_SETPOINT", device_id=5,
    #                 values={"SETPOINT": 1500.0})
    try:
        can_msg = msg.to_can_message()
        print("as can.Message ->", can_msg)
    except ImportError:
        print("(install python-can to get a can.Message; raw tuple:)",
              msg.to_tuple())