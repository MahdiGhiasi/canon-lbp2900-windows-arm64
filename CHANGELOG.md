# Changes

**0.1.2 — 2026-12-01**

- Keep completed and canceled documents out of the print queue during file locks, retries, and recovery. Windows receives a successful submission response even if the worker has already picked up the document.
- Match decoder, ejection, and completion counters to the current page. Report a busy printer, open cover, jam, missing cartridge, and empty tray separately.
- Preserve the physical aspect ratio of PWG raster pages with different horizontal and vertical resolutions.
- Verify ownership of an existing Windows queue during setup. Update the native encoder only when the helper is idle and restore the previous application files if a file replacement fails.

**0.1.1 — 2026-12-01**

- Fix scrambled output on large image pages. The USB helper now checks the printer's available buffer space, starts the print engine when the buffer fills, and sends the rest of the page as space becomes available.
- Release the spool document's file handle after an interrupted transfer so Windows can hold the job for review.

**0.1.0 — 2026-11-20**

Initial public source and installer package for Windows 11 ARM64 and Canon LBP2900 over USB.

- Install through **Install.cmd**, including Python through WinGet, private rendering libraries, sign-in startup, and elevated queue registration.
- Remove the installation through **Uninstall.cmd**, with confirmation before deleting saved jobs and automatic elevation for queue removal.
- Advertise monochrome, 600 dpi printing through the Microsoft IPP Class Driver.
- Detect USB power and connection changes and update the Windows queue's Offline status.
- Hold interrupted jobs for review and preserve pending jobs across helper restarts.
- Restrict the IPP listener to loopback, reject browser-origin requests, and bound request size, connection count, and unfinished jobs.
- Include native encoder source, deterministic release packaging, binary hashes, third-party notices, and protocol regression tests.
