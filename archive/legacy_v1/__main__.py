"""Run the archived v1 manager from the repository folder: python -m archive.legacy_v1"""
import tkinter as tk
from .gui import APIProviderManagerGUI


def main():
    root = tk.Tk()
    APIProviderManagerGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
