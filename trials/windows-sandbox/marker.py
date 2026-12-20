"""Trial only: leave a dummy file that says who wrote it and whether from inside an AppContainer."""
import ctypes as C
import getpass
import sys

tok, val, n = C.c_void_p(), C.c_uint32(), C.c_uint32()
C.windll.advapi32.OpenProcessToken(C.c_void_p(-1), 8, C.byref(tok))
C.windll.advapi32.GetTokenInformation(tok, 29, C.byref(val), 4, C.byref(n))
with open(sys.argv[1], "w") as f:
    f.write(f"user={getpass.getuser()} appcontainer={val.value}")
