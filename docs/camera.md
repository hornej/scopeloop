# i.MX 95 camera preview

ScopeLoop reads a camera on an Ezurio Nitrogen95 SMARC DVK over Ethernet or
ordinary Wi-Fi. The board captures the Arducam once and shares H.264 frames
through a local socket. The preview and the optional touchscreen sender are
independent clients. The preview works with the touchscreen sender stopped.
No frame comes from the HaLow interface. The MU serves the preview over its
existing private Tailscale HTTPS connection.

## Watch

1. Sign in to Tailscale as the bench owner. Open the MU dashboard and choose
   **Camera → Request preview**. If a request already exists, choose **Review request**.
2. Verify that the scene is safe to share and get the current operator's idle
   handoff for this preview. Choose **Confirm idle handoff** and confirm to start.
3. The first frame arrives after a keyframe. Choose **Stop preview** to finish.
   **View preview** rejoins the running job. A preview ends after five minutes
   or about 30 seconds after the last viewer disconnects. A new one requires a
   fresh handoff.

The server waits up to 20 seconds for the first complete image and eight seconds
for each subsequent frame. A stalled stream ends the job.

The browser displays a 960 × 540 Motion JPEG preview capped at 10 fps.
Actual frame rate depends on the input and connection. Slow viewers skip frames.
ScopeLoop stores job metadata, session events and the frame count. It does not
store video or send frames to an AI model. Treat the view as private and
potentially delayed. It is unsuitable for timing measurements or safety decisions.

Only the admin can request, approve, watch or stop a preview. A client can
request a waiting job using `bench_submit` with workflow `camera`, a unique
request ID and `{}` parameters. Hardware access requires human approval on the
dashboard. Loading status or requesting the image cannot start a camera.

## Configure a direct camera

Keep the actual addresses, interface, SSH files and product details outside
the repository. Follow [bench operations](bench-operations.md) before deploying.
The MU needs OpenSSH and the shared server. The board needs Python 3.10+,
iproute2, systemd with transient units and private network namespaces, and
GStreamer with shmsink, shmsrc, h264parse, v4l2h264dec, queue, videorate, videoscale,
videoconvert, jpegenc, multipartmux and fdsink. Tested on Summit with GStreamer
1.26.6. The hardware decoder must support NV12 scaling. Check the board's
[Ezurio setup guide](https://www.ezurio.com/documentation/quick-start-guide-nitrogen95-smarc-evaluation-kit)
for camera configuration. No ScopeLoop installation is needed on the kit.

1. Install the kit's separate local camera source service and configure its
   optional display sender to use the same source. It must publish H.264
   byte-stream access units with headers at every keyframe to a protected
   GStreamer shmsink socket. The source unit should use PrivateNetwork=yes,
   StopWhenUnneeded=yes and a 0700 runtime directory. Check the sensor and
   saved camera profile before starting either client. Install
   [imx95_preview.py](../deploy/imx95_preview.py) in a protected directory on the
   **camera** kit. Beside it, create a private `video.json` with the local
   source unit, socket and an explicit list of wired or regular Wi-Fi devices.
   Adapt this example to the kit.

   ```json
   {"interfaces":["eth0","wlan0"],"source_unit":"nitrogen95-camera-source.service","socket":"/run/nitrogen95-camera/video.sock"}
   ```

2. Provision a dedicated key for the MU service account. Pin the verified board
   host key. The board account must be able to start the transient systemd
   preview, lock the helper in `/run` and use the decoder. Limit this key to the
   fixed command below. Preserve existing keys. Use absolute paths and make
   the helper and its configuration writable only by the administrator.

   ```text
   no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,command="/usr/bin/python3 -I -B /PATH/imx95_preview.py" ssh-ed25519 PUBLIC_KEY
   ```

3. Configure a private OpenSSH file accessible to the service outside its
   protected home directory. Set Host, HostName, User, IdentityFile,
   UserKnownHostsFile and, if needed, HostKeyAlias. Use a stable management IPv4 address or
   DHCP reservation. Check that an unrelated command is refused. In the MU's
   private YAML, add the matching Host alias

   ```yaml
   instruments:
     camera:
       type: imx95
       host: camera-kit
       ssh_config: /path/to/private/camera/config
   ```

4. Verify the installed wheel, MCP discovery, and admin-only workflow. After a
   handoff, verify changing images, stop and check that the board's helper and
   decoder exited. If the display is active, its stream should continue. A missing keyframe,
   malformed data, SSH failure or stall fails the job. Check local source status,
   addresses, decoder availability and the pinned key before retrying. A board
   image switch may require reprovisioning the restricted key and helper.

Version 0.4.2 requests only `scopeloop-camera-local`. Upgrade the kit helper
and MU together. There is no fallback to the older packet-based command.
The helper checks that the SSH address and return route match an allowed
management interface and refuses the Morse USB radio. The decoder runs with
PrivateNetwork=yes and writes JPEGs through the SSH pipe. The MU holds a
host lease and keeps just the latest frame. The preview adds no listening port.
Stop the preview before changing the shared camera resolution or encoder profile.
To remove access, stop the preview, revoke just its key, remove the private
camera configuration and roll back the MU release in an idle window.
