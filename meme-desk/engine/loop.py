"""Engine daemon entry point: python -m engine.loop"""
from .ops import loop_main

if __name__ == "__main__":
    loop_main()
