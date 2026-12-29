<p align="center">
  <img src="docs/banner.png" alt="Touchpad Whiteboard: a laptop on a desk with handwriting on its screen" width="100%">
</p>

<h1 align="center">Touchpad Whiteboard</h1>

<p align="center">
  <b>Write by hand on your laptop's touchpad and see it on a clean, full-screen whiteboard.</b><br>
  No tablet. No pen. Nothing to install except Python.
</p>

<p align="center">
  <img alt="Windows" src="https://img.shields.io/badge/platform-Windows-2538c9">
  <img alt="Python 3.8+" src="https://img.shields.io/badge/python-3.8%2B-127f3c">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-d3202c">
  <img alt="Single file" src="https://img.shields.io/badge/single-file-17181c">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-f2c81e"></a>
</p>

<p align="center">
  <img src="docs/writing.gif" alt="Handwriting appearing letter by letter: hello my name is malak" width="760">
</p>

## Why

I think better when I write by hand, but my laptop has no pen and no touchscreen, and tablets are expensive.
Every laptop already has a surface that follows a finger, though: the touchpad. This project turns it into the paper.

A normal app only gets mouse movement from the touchpad. This one reads the **real position of your finger**, so the touchpad behaves like a small writing tablet.

## Features

| | |
|---|---|
| **Smooth pen, tidy words**<br>Hold `Ctrl` and slide your finger. When you pause, the word is smoothed and set on one line. One undo brings your own writing back. | <img src="docs/smooth.gif" alt="A word climbing off the line, then set straight on it" width="380"> |
| **The whole touchpad as paper**<br>Double-tap, then write each letter big, all in the same spot. Every letter is resized and placed after the last one. | <img src="docs/writing.gif" alt="Letters lining up into words" width="380"> |
| **Shapes that clean themselves up**<br>Draw a rough circle, box, arrow or star and it becomes a neat one. | <img src="docs/shapes.gif" alt="A rough circle becoming a clean circle" width="380"> |
| **Tables**<br>Pick a size from the menu, then type in the cells. | <img src="docs/table.gif" alt="A table being filled in" width="380"> |
| **Write on PDFs**<br>Open a PDF, highlight it, write on it and export it again. | <img src="docs/pdf.gif" alt="Highlighting a line in a PDF" width="380"> |
| **Quiz mode**<br>Hide an answer behind a cover, guess, then click to reveal it. | <img src="docs/chalk.gif" alt="Covering and revealing a word on a chalkboard" width="380"> |

It also has:

- a **ruler** and a **compass** for exact lines and circles
- white, lined, grid and chalkboard backgrounds, with as many pages as you need
- five colours, a highlighter, an eraser, typed text, undo and redo
- a board library: everything is saved automatically, and boards are saved before you wipe them
- export to PDF or PNG

<p align="center">
  <img src="docs/menu.png" alt="The menu, with pens, tools, shapes and a table picker" width="760">
</p>

## Quick start

**You need** Windows, [Python 3.8 or newer](https://www.python.org/downloads/), and a laptop with a precision touchpad (most recent ones have it).

```
git clone https://github.com/malakabdelkhalek/touchpad-whiteboard.git
cd touchpad-whiteboard
py touchpad_whiteboard.py
```

You can also just download `touchpad_whiteboard.py` and run it. It is a single file.

The whiteboard opens in its own window. Keep the black window open while you write, and close it to stop.

## How to write

**With the cursor (easiest)**

1. Move the cursor to where you want to write.
2. **Hold `Ctrl` and slide your finger.** Let go to lift the pen. You can also click and drag.
3. Pause for a moment and the word lines itself up. `Ctrl` + `Z` brings back exactly what you wrote.

For drawings and maths, press `P` for the **Simple pen**: same ink, never tidied.

**With the whole touchpad**

1. Move the mouse to where you want to write and **double-tap**.
2. Write one letter, big, anywhere on the touchpad.
3. Lift your finger and write the next letter **in the same spot**. Pause a little longer to leave a space.
4. **Double-tap** again to finish. The mouse comes back.

### Shortcuts

| Key | Action | Key | Action |
|---|---|---|---|
| `W` | Write | `V` | Move and resize |
| `P` | Simple pen | `H` | Highlighter |
| `Ctrl` (hold) | Pen down | `Enter` | Finish writing |
| `S` | Draw a shape | `T` | Type text |
| `E` | Eraser | `C` | Cover an answer |
| `R` | Ruler | `O` | Compass |
| `Ctrl` + `Z` | Undo | `Ctrl` + `Y` | Redo |
| `1` to `5` | Colours | | |

Move the mouse to the top of the screen to open the menu.

## How it works

```mermaid
flowchart LR
    A[Finger on<br>the touchpad] --> B[Windows Raw Input<br>HID touch reports]
    B --> C[Python reader<br>ctypes + hid.dll]
    C -->|Server-Sent Events<br>127.0.0.1 only| D[Whiteboard page<br>HTML canvas]
    D --> E[Letters are split,<br>resized and placed<br>on the line]
```

- **Reading the finger.** The program registers for Raw Input from the touchpad (HID usage page `0x0D`, usage `0x05`) and decodes each report with the Windows HID parser. This gives absolute finger positions, not mouse movement.
- **Sending it to the page.** A small local server streams every touch to the browser window. It only listens on your own computer.
- **Finding the letters.** Strokes are grouped using the pause between them, where they start and how they overlap. That is how it knows that the bar of a *t* belongs to the *t*, but that an *L* after an *I* is a new letter.
- **Placing them.** Each finished letter is scaled to the line height and set after the previous one.
- **Lining up a word.** For writing with the cursor, every letter either stands on the line or hangs below it (*g*, *p*, *y*). The program weighs the combinations for the whole word, keeps the calmest one, and moves letters as whole pieces, so their shape is never bent.

On the Python side only the standard library is used: `ctypes`, `http.server`, `threading` and `json`.
The ink is drawn with [perfect-freehand](https://github.com/steveruizok/perfect-freehand) by Steve Ruiz (MIT), which is included in the file.

## Privacy

Your boards stay in the browser on your computer. There is no account and no tracking.
An internet connection is only used to load two fonts, and the PDF libraries when you open or export a PDF.

## Known limits

- Windows only for now.
- Lining up is a guess. With very uneven letters it can get a word wrong: undo it, or switch off **Line up my letters** in Settings.
- With the whole touchpad, very fast writing can join two letters, and the tails of *g*, *p* and *y* sit on the line instead of below it.

## License

Free to use, change and share under the [MIT License](LICENSE).

## Author

**Malak Abdelkhalek**, Data Science and AI engineering student in Tunis.

[GitHub](https://github.com/malakabdelkhalek) · [LinkedIn](https://www.linkedin.com/in/malak-abdelkhalek-5474b12a6)
