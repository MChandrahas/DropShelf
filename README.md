# DropShelf
A temporary drag-and-drop shelf for your files.

![Dragging five files onto the shelf, opening another folder and dragging them all out](docs/demo.gif)

## What it does
DropShelf is a holding zone for files you are moving around. Drag files onto the shelf, go to where you need them, then drag them back out.

- Drag files, folders and text in from any application
- Drag everything out at once, or hold Ctrl to take a single item
- Drop images from a browser to download them
- Collect text snippets as separate files, or in one CSV file
- Pin items to keep them on the shelf after dragging them out
- Search and filter your files

Dragging out copies files; your originals are never moved or deleted. The shelf's own copies of downloaded images and text are removed a week after you drag them out.

### Images and text from the browser
![Dragging a picture and a sentence from Firefox onto the shelf](docs/browser.gif)

Links are saved as small text files.

### Pin an item, or take just one
![Pinning a file, dragging one file out with Ctrl, then dragging the rest](docs/single.gif)

## Installation

### Snap
Build and install it from a checkout:
```bash
sudo snap install snapcraft --classic
snapcraft pack
sudo snap install --dangerous dropshelf_1.1_amd64.snap
```

Tested on Ubuntu 22.04, 24.04 and 26.04 (amd64), in Wayland sessions and in X11 sessions where Ubuntu still offers them.

To use files on USB sticks and other drives:
```bash
sudo snap connect dropshelf:removable-media
```

### Debian/Ubuntu package
Download the latest `.deb` file from the [Releases page](https://github.com/MChandrahas/DropShelf/releases), or build it with `bash packaging/build_deb.sh`. Then:
```bash
sudo apt install ./dropshelf_1.1_all.deb
```
The `.deb` needs GTK 4.10 and libadwaita 1.4 or newer (Ubuntu 24.04, Debian 13). The snap brings its own.

### From source
```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
python3 main.py
```

## Keyboard shortcuts
| Key | Action |
|-----|--------|
| Ctrl + drag | Drag a single file instead of all |
| Backspace or Delete | Remove the selected file from the shelf |
| Shift + Delete | Clear the shelf |
| Ctrl + F | Search |
| Ctrl + P | Preview the selected file |
| Ctrl + Shift + P | Pin or unpin the selected file |
| Ctrl + D | Lock mode (read-only) |
| Ctrl + ? | Show shortcuts |
| Ctrl + Q | Quit |

Closing the window keeps DropShelf running in the background; launch it again to bring it back.

## Drag-and-drop from a snap
GTK 4 sends dragged files through the desktop's FileTransfer portal. The portal refuses the kind of file handle GTK uses when it comes from a snap (`Can't export file`), so dropping into Files silently did nothing. When it runs as a snap, DropShelf offers a plain `text/uri-list` instead, which works under strict confinement.

## Tests
```bash
python3 test_main.py
```

## License
GPL-3.0. See [LICENSE](LICENSE) file.
