"""Start Buddy Lite for Mac:  python BuddyMac.py   (or  --selftest OUT_DIR  for the end-to-end check)."""
import sys

if "--desktop" in sys.argv:
    from buddy_mac.desktop import main
else:
    from buddy_mac.app import main

if __name__ == "__main__":
    main()
