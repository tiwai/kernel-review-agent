# ksexp-db

Maps commit IDs between SUSE kernel-source.git and the expanded kernel tree
(via the `suse-commit:` trailer), with the first (base-most) branch of each commit.

    # base branches first: a commit belongs to the first listed branch reaching it
    ./ksexp-db init SLE15-SP6-LTSS fixes/linux-6.4 SLE15-SP7
    ./ksexp-db update                 # incremental, all tracked branches
    ./ksexp-db add-branch SL-16.0     # track another branch (--before BR to insert)
    ./ksexp-db rebuild                # rescan from scratch
    ./ksexp-db query 4215f09ba964     # full/abbreviated SHA, either tree
    ./ksexp-db query --src --only exp 96643338   # expanded ID only (also: src, branch)
    ./ksexp-db convert [--exp|--src] [--keep] < in.txt > out.txt   # bulk, one ID per line
    ./ksexp-db branches

Options: `-d DB` (or `$KSEXP_DB`, default `./ksexp.db`); `init` takes `--exp-repo`,
`--src-repo`, `--remote` (default `origin`). Query output: `--format text|tsv|json`.

Databases created by older versions should be rebuilt with `rebuild`.

Tests: `python3 -m unittest discover tests`
