# synology-scripts

A collection of scripts I use on my Synology NAS

Each script stands alone: copy the one you need onto your NAS, edit the settings at the top, and run it.

| Folder | What's in it |
| --- | --- |
| [`certs`](./certs) | Checking, deploying and copying SSL certificates |
| [`docker`](./docker) | Inspecting containers, networks and ports, and updating Docker Compose |
| [`hyper_backup`](./hyper_backup) | Converting a Hyper Backup cloud backup into a Hyper Backup Vault backup |
| [`misc`](./misc) | Reverse proxy, Synology Drive and housekeeping jobs |

---

## Certificates

### [Check (and Update) Synology SSL Certs](./certs/check_certs.md)

Check certificates deployed to Synology NAS against (multiple) renewed certificates

---

### [Copy SSL Certs](./certs/copy_SSL_certs.md)

Copy new certificates and generated keystore to a specified location for use elsewhere on the network

---

### [`push_certs.sh`](./certs/push_certs.sh)

- Copy a renewed certificate and private key to another host over `scp`, then run a restart command on it (set up for a PiKVM by default)
- Edit the variables at the top of the script with the host, user, paths and restart command
- The user running the script needs SSH key authentication to the host

---

## Docker

### [Update Docker Compose Version](./docker/update_docker_compose.md)

Update Synology to the latest version of `docker-compose`

---

### [`showports.sh`](./docker/showports.sh)

- Show LISTEN ports in use on Synology and which containers use them, for easily coming up with new unique ports to use

---

### [`showDockerNetworks.sh`](./docker/showDockerNetworks.sh)

- List every Docker network and its subnets, for picking a free subnet for a new network

---

### [`showContainerLoggers.sh`](./docker/showContainerLoggers.sh)

- Iterate Docker containers and show which logger is configured per container (prep for upgrading Docker)

---

### [`test_containers_behind_vpn.sh`](./docker/test_containers_behind_vpn.sh)

- For containers that are protected behind a VPN, validate their public IP is different than your host, and check for connectivity and DNS resolution.
  - Edit the script to define containers to check, like `CONTAINERS=("prowlarr" "transmission")`

---

### [`capture_docker_stats.sh`](./docker/capture_docker_stats.sh)

- Capture the CPU / Memory stats of running containers continually and store results as JSON for later analysis
- This is useful for watching the resource usage of containers (or a particular container) for troubleshooting.

Run `capture_docker_stats.sh {containername} {-v}` - omitting `containername` defaults to all containers. `-v` outputs to the screen as well as a file.

---

## Hyper Backup

### [Convert a Hyper Backup Cloud Backup into a Vault Backup](./hyper_backup/hbk_convert.md)

Turn a Hyper Backup backup made to a cloud service (Dropbox, for example) into one that Hyper Backup Vault can host, keeping its version history

---

## Miscellaneous

### [`fix_nginx_auth.sh`](./misc/fix_nginx_auth.sh)

- This script fixes NGINX entries which have been escaped inappropriately by DSM Reverse Proxy changes (bug in 7.2+)
- Once you've added custom headers `Authorization` to your Reverse Proxy in the DSM UI, you can run this script after saving.
- You will need to run the script after each edit of ANY Reverse Proxy since the DSM UI regenerates all settings (and breaks escaping) with any change to any RP entry.

Changes

```
  proxy_set_header  Authorization  \"Basic\ 9KcJl4yWkA+ZCmqkMoq9Zg==\"
```

to

```
  proxy_set_header  Authorization  "Basic 9KcJl4yWkA+ZCmqkMoq9Zg=="
```

Edit the `USERNAME` and `PASSWORD` variables at the top of the script file with the username and password desired for use in your nginx config, and it will unescape the string and automatically generate the correct entry for that username/password combination (base64 encoded)

This is very useful for fixing the `Radarr.Http.Authentication.BasicAuthenticationHandler|Basic was not authenticated. Failure message: Authorization header missing.` errors in Radarr when running behind a reverse proxy, for example.

---

### [`removeAppleHiddenFiles.sh`](./misc/removeAppleHiddenFiles.sh)

- Deletes Apple 'hidden' files from the `/volume1/Media` folder (edit to add more folders)

---

### [`disable_full_home_folder_shares_synodrive.sh`](./misc/disable_full_home_folder_shares_synodrive.sh)

- Switch Synology Drive back from syncing the whole home folder to syncing only its Drive subfolder

---

### [`backup_raspi.sh`](./misc/backup_raspi.sh)

- Runs on a Raspberry Pi, not the NAS: stops Docker, writes an image backup of the Pi with `image-backup` to a mounted share, checks it with `image-info`, then starts Docker again
- Edit `IMAGE_FILE` and `LOG_FILE` at the top for your paths

## Contributing

PRs are **VERY** welcome here. Many of the recent updates have been contributed by users just like you.

1. Open an [Issue](https://github.com/telnetdoogie-labs/synology-scripts/issues) and wait for a maintainer to agree on the approach. You can skip this for a small bug fix.
2. [Fork the repo](https://github.com/telnetdoogie-labs/synology-scripts/fork)
3. Make and test your change on real hardware.
4. Submit a PR back to this repo, and link the Issue if you opened one.
5. Provide details on what you did, what you've tested it on, and the results of those tests.

Using AI? Follow [AGENTS.md](AGENTS.md): start your issue or PR with its `AI-assisted:` line, read everything before you submit it, and keep to one AI-assisted PR at a time. PRs that no person has read will be closed without review.
