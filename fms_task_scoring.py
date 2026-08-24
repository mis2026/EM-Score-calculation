"""Entry point: streamlit run fms_task_scoring.py

The implementation lives in the fms_scoring package; this shim keeps the
original launch command working.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fms_scoring.app import main  # noqa: E402

# Streamlit executes the target script with __name__ == "__main__".
if __name__ == "__main__":
    main()
