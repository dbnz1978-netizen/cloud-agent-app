"""Run Cloud Agent from source without requiring a packaged executable."""
import runpy

if __name__ == "__main__":
    runpy.run_module("app.main", run_name="__main__")
