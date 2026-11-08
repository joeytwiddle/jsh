#!/bin/sh
set -e

# This will swap around the Caps_Lock and Left Control keys
# Running it a second time will swap them back again
xmodmap - << !
remove Lock = Caps_Lock
remove Control = Control_L
keysym Control_L = Caps_Lock
keysym Caps_Lock = Control_L
add Lock = Caps_Lock
add Control = Control_L
!
