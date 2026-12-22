#!/bin/bash
# a second board: its own data folder and port, the fake claude as its engine
cd /home/person/board
export BOARD_DATA=/tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/data BOARD_PORT=7931 BOARD_SESSION=simsession BOARD_CLAUDE=/tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/fake_claude.py   BOARD_SETTINGS=/tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/settings.json BOARD_AUTHORITY=/home/person/board/authority.example.md FAKE_LOG=/tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/fake.log
export PATH=/tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/bin:$PATH
exec python3 -I server.py >> /tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/board.log 2>&1
