# Uninstalling the coordinator

This page covers each way of installing the coordinator described in
[install.md](install.md). For the Python tools (`llm-bridge`, workers, `llm-usage` and
the others) see [../llm-bridge/uninstall.md](../llm-bridge/uninstall.md).

Every method below ends with a check that no service, listening port or file remains
except what you chose to keep. The coordinator opens one TCP port (8443 by default) and
writes only to its data directory.

## Keep what you want first

Take a backup before removing anything that holds the data directory. A backup
restores on another host and another architecture.

```sh
# container
docker compose exec coordinator bridge-coordinator backup --output /data/final.sqlite3
docker compose cp coordinator:/data/final.sqlite3 .
# native
sudo -u bridge bridge-coordinator backup --data-dir /var/lib/bridge-coordinator --output /var/lib/bridge-coordinator/final.sqlite3
sudo cp /var/lib/bridge-coordinator/final.sqlite3 .
```

The CA (`ca.pem`, `ca.key`), the server key and the setup token are in the same data
directory. Copy the CA files too if workers or browsers should keep trusting the same
CA after a reinstall.

## Container deployment

Run these in the folder that holds `compose.yaml`.

```sh
docker compose down                      # stops and removes the container and its network; keeps the volume
docker image rm llm-bridge-coordinator:latest    # or the image named in BRIDGE_IMAGE
rm -f .env                               # only if you created one
```

The next command permanently deletes the `bridge-data` volume: the database, the CA,
the server keys and every backup stored in it.

```sh
docker compose down --volumes
```

If you started the Tailscale profile, stop it with the profile flags:

```sh
docker compose --env-file tailscale.env --profile tailscale down
```

The next commands permanently delete `bridge-data` and the Tailscale volumes (the
node's identity and certificates), and `tailscale.env` with its auth key.

```sh
docker compose --env-file tailscale.env --profile tailscale down --volumes
rm -f tailscale.env
```

If you installed the `llm-bridge-coordinator` command with `install-cli.sh`, remove it
and its record of the compose folder:

```sh
sudo rm -f /usr/local/bin/llm-bridge-coordinator /etc/llm-bridge-coordinator/compose-dir
sudo rmdir /etc/llm-bridge-coordinator
```

Check:

```sh
docker ps -a --filter name=coordinator   # no coordinator container
docker volume ls | grep -E 'bridge-data|tailscale'   # nothing, unless you kept a volume
ss -ltn | grep :8443                     # nothing listening
```

## Native install with systemd

`deploy/install.sh` creates the `bridge` user, `/usr/local/bin/bridge-coordinator`,
`/usr/local/bin/llm-bridge-coordinator`, `/usr/share/bridge-coordinator/web`,
`/var/lib/bridge-coordinator` and the unit `bridge-coordinator.service`.

```sh
sudo systemctl disable --now bridge-coordinator
sudo rm -f /etc/systemd/system/bridge-coordinator.service
sudo rm -rf /etc/systemd/system/bridge-coordinator.service.d    # drop-ins from `systemctl edit`
sudo systemctl daemon-reload
sudo rm -f /usr/local/bin/bridge-coordinator /usr/local/bin/llm-bridge-coordinator
sudo rm -rf /usr/share/bridge-coordinator
```

The next commands permanently delete `/var/lib/bridge-coordinator` (database, CA, keys
and backups) and the `bridge` user that owns it.

```sh
sudo rm -rf /var/lib/bridge-coordinator
sudo userdel bridge
```

Check:

```sh
systemctl status bridge-coordinator      # Unit could not be found
ss -ltn | grep :8443                     # nothing listening
ls /usr/local/bin/bridge-coordinator /var/lib/bridge-coordinator   # No such file or directory
id bridge                                # no such user
```

If you used `deploy/install.sh --prefix DIR`, nothing was installed on the host: delete
`DIR`.

## Windows

The coordinator on Windows is a plain executable that you started yourself or wrapped
in a service with your own tool.

```powershell
# Stop it: close the PowerShell window running serve, or stop the service you created.
Stop-Service bridge-coordinator              # only if you registered a service under this name
sc.exe delete bridge-coordinator             # removes that service registration
Remove-Item .\bridge-coordinator.exe
```

The next command permanently deletes the data directory: database, CA, keys and backups.

```powershell
Remove-Item -Recurse -Force $env:LOCALAPPDATA\bridge-coordinator
```

Check: `Get-NetTCPConnection -LocalPort 8443` reports no listener, and
`Get-Service bridge-coordinator` reports that the service does not exist.

## Firewall rules

If you added the port 8443 rules from [Network placement](install.md#network-placement),
remove them. With ufw (use the source range you allowed):

```sh
sudo ufw delete allow from 192.168.1.0/24 to any port 8443 proto tcp
sudo ufw delete deny 8443/tcp
```

With nftables, delete the lines for port 8443 from `/etc/nftables.conf`. If that file
starts with `flush ruleset`, `sudo nft -f /etc/nftables.conf` then removes the live rules.
Otherwise list them with `sudo nft -a list chain inet filter input` and delete each with
`sudo nft delete rule inet filter input handle <number>`.

## After removal

Workers that were enrolled with this coordinator keep their enrolment file and try to
reconnect. On each worker run `llm-bridge worker unenroll`, and on each client machine
`llm-bridge remote logout` (see [../llm-bridge/uninstall.md](../llm-bridge/uninstall.md)).
Remove the coordinator CA from the browsers and operating systems where you imported it.
