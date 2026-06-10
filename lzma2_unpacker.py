import os
import sys
import lzma
import tarfile
import ctypes
import argparse
import time


class NonSeekableHolePuncher:
    """
    A non-seekable file wrapper that reads an underlying file stream
    and aggressively punches holes in it to free space on disk.
    
    By being non-seekable, it forces lzma.open() to stream process
    the archive instead of attempting to seek to the end for the index.
    """

    def __init__(self, filepath, chunk_size=1*1024*1024):
        self.filepath = filepath
        self.chunk_size = chunk_size
        self.file_size = os.path.getsize(filepath)
        
        self.f = open(filepath, 'r+b')
        self.fd = self.f.fileno()
        
        self.is_windows = (os.name == 'nt')
        
        if self.is_windows:
            import msvcrt
            import ctypes
            
            self.wintypes = ctypes.wintypes
            self.kernel32 = ctypes.windll.kernel32
            
            self.handle = msvcrt.get_osfhandle(self.fd)
            
            # Enable sparse file support on Windows (NTFS)
            kernel32 = ctypes.windll.kernel32
            ret = ctypes.c_ulong()
            
            # FSCTL_SET_SPARSE = 590020
            res = self.kernel32.DeviceIoControl(self.handle, 590020, None, 0, None, 0, ctypes.byref(ret), None)
            
            if not res:
                print("[!] Warning: Could not enable sparse file support on this volume.")
                
            self.DeviceIoControl = self.kernel32.DeviceIoControl
        
        else:
            # Linux (ext4, btrfs, xfs, etc.)
            import ctypes.util
            
            libc_path = ctypes.util.find_library("c")
            
            if libc_path:
                self.libc = ctypes.CDLL(libc_path)
            
            else:
                self.libc = ctypes.CDLL(None)
                
            if hasattr(self.libc, 'fallocate'):
                self.libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong]
                self.libc.fallocate.restype = ctypes.c_int
            
            else:
                print("[!] Error: 'fallocate' not found in libc. Hole punching won't work!")
                sys.exit(1)
                
        self.mode = "windows_hole_punch" if self.is_windows else "linux_try_collapse"
        self.block_size = 4096
        
        if not self.is_windows:
            try:
                self.block_size = os.statvfs(filepath).f_bsize
            
            except Exception:
                pass
                
        self.last_punched = 0
        self.bytes_read = 0
        self.start_time = time.time()
        self.last_print_time = self.start_time
        
    def read(self, size=-1):
        data = self.f.read(size)
        
        if not data:
            return b""
            
        self.bytes_read += len(data)
        
        pos = self.f.tell()
        
        if self.mode == "linux_try_collapse":
            if pos >= self.chunk_size:
                aligned_len = (pos // self.block_size) * self.block_size
                
                if aligned_len > 0:
                    FALLOC_FL_COLLAPSE_RANGE = 0x08
                    res = self.libc.fallocate(self.fd, FALLOC_FL_COLLAPSE_RANGE, 0, aligned_len)
                    
                    if res == 0:
                        self.f.seek(pos - aligned_len)
                        self._print_progress()
                    
                    else:
                        self.mode = "linux_hole_punch"
                        self.last_punched = 0
                        
        if self.mode in ("windows_hole_punch", "linux_hole_punch"):
            if pos - self.last_punched >= self.chunk_size:
                self._punch_hole(self.last_punched, pos)
                self.last_punched = pos
                self._print_progress()
            
        return data

    def _punch_hole(self, start, end):
        length = end - start
        
        if self.is_windows:
            ret = ctypes.c_ulong()
            args = (ctypes.c_longlong * 2)(start, end)
            
            # FSCTL_SET_ZERO_DATA = 622792
            res = self.DeviceIoControl(self.handle, 622792, ctypes.byref(args), 16, None, 0, ctypes.byref(ret), None)
            
            if not res:
                raise OSError(f"DeviceIoControl FSCTL_SET_ZERO_DATA failed: {ctypes.WinError()}")
        
        else:
            # Linux fallocate
            FALLOC_FL_KEEP_SIZE = 0x01
            FALLOC_FL_PUNCH_HOLE = 0x02
            mode = FALLOC_FL_KEEP_SIZE | FALLOC_FL_PUNCH_HOLE
            
            res = self.libc.fallocate(self.fd, mode, start, length)
            
            # If hole punching fails, we must abort to prevent consuming 2x space.
            if res != 0:
                raise OSError(f"fallocate failed with error code: {res}. Make sure the filesystem (e.g., ext4) supports hole punching and the file has write permissions.")

    def seekable(self):
        # Extremely important: forces lzma module to stream the file natively
        return False
        
    def get_physical_size(self):
        if self.is_windows:
            size_high = self.wintypes.DWORD()
            size_low = self.kernel32.GetCompressedFileSizeW(self.filepath, ctypes.byref(size_high))
            
            if size_low == 0xFFFFFFFF and ctypes.GetLastError() != 0:
                return self.file_size
            
            return (size_high.value << 32) + size_low
        
        else:
            try:
                return os.stat(self.filepath).st_blocks * 512
            
            except AttributeError:
                return self.file_size
        
    def _print_progress(self):
        current_time = time.time()
        
        if current_time - self.last_print_time >= 1.0:
            elapsed = current_time - self.start_time
            speed = (self.bytes_read / 1024 / 1024) / elapsed if elapsed > 0 else 0
            percent = (self.bytes_read / self.file_size) * 100
            phys_size = self.get_physical_size()
            
            sys.stdout.write(f"\r[*] Progress: {percent:.2f}% | Processed: {self.bytes_read / (1024**3):.2f} GB | Physical Size: {phys_size / (1024**3):.2f} GB | Speed: {speed:.2f} MB/s")
            sys.stdout.flush()
            
            self.last_print_time = current_time

    def close(self):
        pos = self.f.tell()

        if self.mode == "linux_try_collapse":
            aligned_len = (pos // self.block_size) * self.block_size
            
            if aligned_len > 0:
                FALLOC_FL_COLLAPSE_RANGE = 0x08
                res = self.libc.fallocate(self.fd, FALLOC_FL_COLLAPSE_RANGE, 0, aligned_len)
                
                if res == 0:
                    self.f.seek(pos - aligned_len)
                
                else:
                    self.mode = "linux_hole_punch"
                    self.last_punched = 0

        if self.mode in ("windows_hole_punch", "linux_hole_punch"):
            if pos > self.last_punched:
                self._punch_hole(self.last_punched, pos)
                self.last_punched = pos
                
        self._print_progress()
        print()
        
        self.f.close()


def main():
    parser = argparse.ArgumentParser(description="In-place Tar XZ Extractor (Cross-Platform & Low Memory)")
    parser.add_argument("archive", help="Path to the .tar.xz file")
    parser.add_argument("-o", "--output", default=".", help="Output directory for extracted files")
    parser.add_argument("--chunk-size", type=int, default=1, help="Chunk size in MB for hole punch (default: 1 MB)")
    
    args = parser.parse_args()
    
    if not os.path.exists(args.archive):
        print(f"Error: Archive '{args.archive}' not found.")
        sys.exit(1)
        
    os.makedirs(args.output, exist_ok=True)
    chunk_bytes = args.chunk_size * 1024 * 1024
    
    print(f"Starting in-place extraction of '{args.archive}' to '{args.output}'")
    print("WARNING: This process destructively modifies the archive file by punching holes.")
    print("If interrupted, the archive will be permanently corrupted.")
    print("Press Ctrl+C to abort now, or wait 5 seconds to continue...")
    
    try:
        time.sleep(5)
    
    except KeyboardInterrupt:
        print("\nAborted by user.")
        sys.exit(0)

    stream = NonSeekableHolePuncher(args.archive, chunk_size=chunk_bytes)
    
    try:
        # lzma.open dynamically decodes .xz, LZMA2, handles multi-streams perfectly,
        # and has minimal memory overhead when backed by a non-seekable stream.
        with lzma.open(stream, 'r') as lz_f:
            with tarfile.open(fileobj=lz_f, mode='r|') as tar:
                if hasattr(tarfile, 'data_filter'):
                    tar.extractall(path=args.output, filter='data')
                
                else:
                    tar.extractall(path=args.output)
                    
    except EOFError:
        print("\n[!] EOF reached. Extraction might be incomplete.")
    
    except Exception as e:
        print(f"\n[!] Error during extraction: {e}")
    
    finally:
        stream.close()
        
    print("\nExtraction process finished.")


if __name__ == "__main__":
    main()
