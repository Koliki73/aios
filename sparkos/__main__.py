"""python -m sparkos  → запуск SparkOS с окном."""
from .shell import main

# multiprocessing spawn re-imports the main module as ``__mp_main__``.
# Never recursively launch a second UI/server in a scheduled-run child.
if __name__ == "__main__":
    main()
