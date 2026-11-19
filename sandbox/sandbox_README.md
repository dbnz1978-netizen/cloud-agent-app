# Portable sandbox runtime

Cloud Agent stores all persistent sandbox files beside `CloudAgent.exe` in the `sandbox` subfolder. It does not use `%LOCALAPPDATA%` for the runtime.

On first launch it installs the following directories here:

- `python/` — Python Embeddable x64 3.13.17;
- `libs/` — pip, Selenium, Requests and dependencies;
- `browser/chrome/` — Chrome for Testing Stable x64;
- `browser/chromedriver.exe` — matching ChromeDriver.

The paths are resolved from the current EXE/project directory, not from a fixed drive letter. Copy the entire `CloudAgent` folder when moving to another PC or USB drive.
