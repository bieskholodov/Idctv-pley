-- Mouse wheel controls laptop and DLNA TV volume through the app.
local runtime = os.getenv("XDG_RUNTIME_DIR") or ("/run/user/" .. tostring(os.getenv("UID") or "1000"))
local socket_path = runtime .. "/idctv-pley-volume.sock"

local function send_volume(direction)
    local py = "import socket,sys; s=socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM); s.sendto(sys.argv[1].encode(),sys.argv[2]); s.close()"
    mp.command_native_async({
        name = "subprocess",
        args = {"python3", "-c", py, direction, socket_path},
        playback_only = false,
        capture_stdout = false,
        capture_stderr = false,
    }, function() end)
end

mp.add_forced_key_binding("WHEEL_UP", "idctv-volume-up", function()
    send_volume("up")
end)
mp.add_forced_key_binding("WHEEL_DOWN", "idctv-volume-down", function()
    send_volume("down")
end)
