# Optional relay: reverse SSH tunnels to the client side

You need this only when the machine running the gateway cannot open connections to the compute nodes. That happens
when the RL training runs on a different cluster from the CPU nodes that host the sandboxes. If the gateway can reach
the nodes, skip all of this: start the gateway with `--registry-dir $SBX_HOME/registry` on a filesystem it shares
with the pilots, or with `--backends`.

## How it works

```
gateway host                        login node (can reach the nodes)            compute node
127.0.0.1:9100+k  <==== ssh -R ====  relay/relayd.py + relay_ssh.sh  -------->  sbxd on <node ip>:<port>
```

1. Each pilot writes `$SBX_HOME/registry/<job>.json` (`ip`, `port`, `slot`).
2. `slurm/relay/relayd.py` runs on a host that can reach the nodes, usually a login node. For every pilot whose job is
   running, it holds one `ssh -N -R 127.0.0.1:<base+slot>:<ip>:<port> <gateway host>`, restarts it when it drops,
   and removes it when the job ends.
3. The gateway runs with `--backends 127.0.0.1:<base>-<base + slots - 1>` and finds each pilot at the tunnel's end.

The connection goes out from the cluster to the gateway host, so nothing on the cluster needs an inbound port.

## Setup

1. Create a dedicated key on the relay host: `ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519_sbxrelay`.
2. Restrict it in `~/.ssh/authorized_keys` on the gateway host, so that it can only open the listening ports the pool
   uses and nothing else:

   ```
   restrict,port-forwarding,permitlisten="127.0.0.1:9100",permitlisten="127.0.0.1:9101",...,permitlisten="127.0.0.1:9115",command="/bin/false" ssh-ed25519 AAAA... sbxrelay
   ```

   With this line, asking for a shell runs `/bin/false`, and `-R` on any port outside the list is refused. If you
   need a jump host (`SBX_RELAY_JUMP`), also add `permitopen="<gateway host>:22"` on the jump host's copy of the key.
3. Put the gateway host's key in `~/.ssh/known_hosts.sbxrelay` (`StrictHostKeyChecking=yes` is on).
4. In `open-daytona.env`, set `SBX_RELAY_TARGET=user@gateway-host` and optionally `SBX_RELAY_JUMP`,
   `SBX_RELAY_PORT_BASE` (default 9100) and `SBX_MAX_SLOTS` (default 16, the number of `permitlisten` entries).
5. Run `relayd.py` under `systemd --user` (`slurm/relay/open-daytona-relay.service.example`) or another supervisor.

`relay_ssh.sh` runs ssh with `BatchMode=yes`. If a host ever asks for a password or a second factor, the tunnel fails
without answering, and `relayd.py` backs off for 15 minutes after an authentication refusal.

## Security notes

- The token travels in plain HTTP from the gateway to the daemons. Through the relay that hop is inside SSH, but the
  daemons themselves listen on the nodes' cluster addresses. Treat the cluster network as the trust boundary.
- Keep the gateway bound to an address only your training jobs can reach.
