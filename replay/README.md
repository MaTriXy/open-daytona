# Record and replay

`replay/` compares environment fidelity across sandbox backends without a model. `record.py` wraps a harness's
sandbox and writes each episode's commands, outputs, exit codes and timing to a JSONL trace; `replay.py` replays
traces against a backend at the recorded times and concurrency; `compare.py` reports create and exec latency, exit
code and output agreement with the recording, and per-episode grade agreement between two runs. Any backend with an
async `exec` and `write_file` plugs in through `--backend module:Factory`.
