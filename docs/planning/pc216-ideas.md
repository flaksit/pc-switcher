First, analyse/profile where time really is spent and how many times. Analyze/report numbers based on full, smoke and per area runs.

The ideas/options we already voiced and implemented (maybe partly) in the past:
- cross-job/area/logic/module interleaving in sync runs (keep marks correct!)
- parallel run of fixture, setup/teardown/cleanup
- don't cleanup if not needed
- disable sync steps/features (btrfs snapshots, disk-monitor, install_on_target, ...)

Check if these are well implemented or if they can be pushed further.