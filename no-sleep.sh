#!/usr/bin/env bash
# Run as root, after X :99 is up. Keeps the projector from sleeping.
export DISPLAY=:99
xset s off
xset s noblank
xset -dpms
sleep 1
xset -dpms 2>/dev/null
true
