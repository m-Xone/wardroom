"""Trial only: dummy things outside the sandbox. `victim SECRET` holds a string in memory; `window` shows one colour;
`beat FILE` writes the time to FILE for as long as it lives."""
import ctypes
import os
import sys
import time

if sys.argv[1] == "victim":
    buf = ctypes.create_string_buffer(sys.argv[2].encode())
    print(os.getpid(), ctypes.addressof(buf), flush=True)
    time.sleep(1200)
elif sys.argv[1] == "window":
    import tkinter
    w = tkinter.Tk()
    w.overrideredirect(True)
    w.attributes("-topmost", True)
    w.geometry("200x200+0+0")
    w.configure(bg="#12ab34")
    w.update()
    print("shown", flush=True)
    w.after(1200000, w.destroy)
    w.mainloop()
elif sys.argv[1] == "beat":
    while True:
        with open(sys.argv[2], "w") as f:
            f.write(str(time.time()))
        time.sleep(0.2)
