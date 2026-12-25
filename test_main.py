"""Run with: python3 test_main.py"""
import os
from main import split_drop, name_from_url, image_src

assert split_drop("line one\nline two") == ["line one\nline two"]
assert split_drop("https://a.com/x\r\nfile:///tmp/y\r\n") == ["https://a.com/x", "file:///tmp/y"]
assert split_drop("see https://a.com") == ["see https://a.com"]
assert split_drop(os.path.abspath(__file__)) == [os.path.abspath(__file__)]
assert split_drop("/no/such/path") == ["/no/such/path"]
assert split_drop(" \x00\n") == []

assert name_from_url("https://a.com/cat%20pic.PNG?w=1", "image/png") == "cat pic.PNG"
assert name_from_url("https://a.com/..%2F..%2F.bashrc%2Fx.png", "image/png") == "x.png"
assert name_from_url("https://a.com/photo-15.8", "image/jpeg") == "photo-15.8.jpg"
assert name_from_url("https://a.com/", "image/png") == "downloaded_image.png"
assert name_from_url("https://a.com/..", "image/png") == "downloaded_image.png"
assert name_from_url("https://a.com/pic.webp", "image/webp") == "pic.webp"
assert name_from_url("https://a.com/pic", "image/webp") == "pic.webp"
assert name_from_url("https://a.com/pic", "image/avif") == "pic.avif"
assert len(name_from_url("https://a.com/" + "\u0436" * 300 + ".png", "image/png").encode()) < 255

IMG = b'<img src="https://a.com/p?a=1&amp;b=2" width="4">'
assert image_src(IMG) == "https://a.com/p?a=1&b=2"
assert image_src(IMG.decode().encode("utf-16")) == "https://a.com/p?a=1&b=2"
assert image_src(b'<meta charset="utf-8"><a href="https://a.com/x">\n' + IMG + b"</a>") == "https://a.com/p?a=1&b=2"
assert image_src(b'<a href="https://a.com/x">Read</a>') is None
assert image_src(b"<p>Text</p>" + IMG) is None
assert image_src(IMG + IMG) is None
assert image_src(b'<img src="blob:https://a.com/1">') is None
assert image_src(b"<img>") is None
assert image_src(b"") is None
print("ok")
