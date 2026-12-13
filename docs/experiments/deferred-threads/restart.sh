#!/bin/bash
# stop the test board (kill -9 when $1 = hard) and start it again
pid=$(pgrep -f "python3 -I server.py" | head -1)
if [ "$1" = hard ]; then kill -9 $pid; else kill $pid; fi
for i in $(seq 20); do pgrep -f "python3 -I server.py" >/dev/null || break; sleep 0.5; done
(setsid /tmp/claude-0/-home-user-board/770c90e1-3dc1-5ddc-bed2-088a1772ad3f/scratchpad/sim/run_board.sh &)
for i in $(seq 30); do curl -s -o /dev/null http://127.0.0.1:7931/ && break; sleep 0.5; done
echo restarted
