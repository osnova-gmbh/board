"""The dynamic Board CLI (board/plugins/cli.py): subcommands generated from every provider's describe() spec.

    python -I scripts/board_cli.py --help                      # providers (nothing is loaded)
    python -I scripts/board_cli.py storage-manager --help      # one provider's operations, from its spec
    python -I scripts/board_cli.py --json board plugins        # machine-readable, for the Supervisor and scripts
    python -I scripts/board_cli.py describe                    # the full catalogue as JSON

BOARD_DATA (or --data DIR) names the board's data folder. Also installed as ``board ops ...``."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from board.plugins import cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(cli.main())
