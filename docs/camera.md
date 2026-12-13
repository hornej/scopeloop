# i.MX 95 camera preview

The ScopeLoop dashboard can mirror an existing Nitrogen95 camera stream over
the MU's private Tailscale HTTPS connection. The tested setup uses an Ezurio
Nitrogen95 SMARC DVK with an Arducam and a paired display. The camera must
already be sending H.264/RTP (payload 96) to the display. ScopeLoop leaves the
sensor, encoder, radio settings and display receiver alone.

## Watch

1. Sign in to Tailscale as the bench owner. Open the MU dashboard and choose
   **Camera → Request preview**. If a request already exists, choose **Review request**.
2. Verify that the scene is safe to share and get the current operator's idle
   handoff for this preview. Choose **Confirm idle handoff** and confirm to start.
3. The first frame arrives after a keyframe. Choose **Stop preview** to finish.
   **View preview** rejoins the running job. A preview ends after five minutes
   or about 12 seconds after the last viewer disconnects. A new one requires a
   fresh handoff.

The browser displays a 960 × 540 Motion JPEG preview capped at 10 fps.
Actual frame rate depends on the input and connection. Slow viewers skip frames.
ScopeLoop stores job metadata, session events and the frame count. It does not
store video or send frames to an AI model. Treat the view as private and
potentially delayed. It is unsuitable for timing measurements or safety decisions.

Only the admin can request, approve, watch or stop a preview. A client can
request a waiting job using `bench_submit` with workflow `camera`, a unique
request ID and `{}` parameters. Hardware access requires human approval on the
dashboard. Loading status or requesting the image cannot start a camera.

## Configure a Nitrogen95 sender

Keep the actual addresses, interface, SSH files and product details outside
the repository. Follow [bench operations](bench-operations.md) before deploying.
The MU needs OpenSSH and the shared server. The board needs Python 3.10+,
tcpdump with outbound direction selection, and GStreamer with fdsrc is-live,
pcapparse, rtph264depay, h264parse, v4l2h264dec, queue, videorate, videoscale,
videoconvert, jpegenc, multipartmux and fdsink. Tested on Summit with GStreamer
1.26.6. The hardware decoder must support NV12 scaling. Check the board's
[Ezurio setup guide](https://www.ezurio.com/documentation/quick-start-guide-nitrogen95-smarc-evaluation-kit)
for camera configuration. No ScopeLoop installation is needed on the kit.

1. Verify the sender identity and stream destination. Install
   [imx95_preview.py](../deploy/imx95_preview.py) in a protected directory on the
   **camera** kit. Beside it, create a private `video.json` using the actual
   outgoing video interface, source IPv4, receiver IPv4 and destination UDP port.
   For example, with documentation-only addresses

   ```json
   {"interface":"wlan1","source":"192.0.2.1","peer":"192.0.2.2","port":5600}
   ```

2. Provision a dedicated key for the MU service account. Pin the verified board
   host key. The board account needs permission to read the specified outbound
   flow, lock the helper in `/run` and use the decoder. Limit this key to the
   fixed command below. Preserve existing keys. Use absolute paths and make
   the helper and its configuration writable only by the administrator.

   ```text
   no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,command="/usr/bin/python3 -I -B /PATH/imx95_preview.py" ssh-ed25519 PUBLIC_KEY
   ```

3. Configure a private OpenSSH file accessible to the service outside its
   protected home directory. Set Host, HostName, User, IdentityFile,
   UserKnownHostsFile and, if needed, HostKeyAlias. Use a stable address or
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
   decoder exited while the original sender remains up. A missing keyframe,
   malformed data, SSH failure or stall fails the job. Check sender status,
   addresses, decoder availability and the pinned key before retrying. A board
   image switch may require reprovisioning the restricted key and helper.

The MU requests only `scopeloop-camera`. The helper filters the existing outgoing
video flow without enabling promiscuous mode and decodes a copy on the board.
Only the resized JPEG stream crosses SSH. The MU drains the stream under a
host lease and keeps just the latest frame. The preview adds no listening port.
To remove access, stop the preview, revoke just its key, remove the private
camera configuration and roll back the MU release in an idle window.
