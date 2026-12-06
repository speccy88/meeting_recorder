# Third-party components

The desktop packages contain CPython, PySide6/Qt, Qt Multimedia's FFmpeg libraries, APSW/SQLite, sqlite-vec, OpenAI's Python SDK, NumPy, Pydantic, keyring, PyCryptodome, and supporting packages. The dependency versions and artifact hashes are pinned in [uv.lock](../uv.lock). Keep the license and attribution metadata supplied by those projects when redistributing packages.

- CPython is under the [Python Software Foundation License](https://docs.python.org/3/license.html).
- Qt for Python offers [LGPLv3, GPLv3, and commercial terms](https://doc.qt.io/qtforpython-6/licenses.html). The application dynamically loads Qt libraries. Qt source is available from the [Qt downloads archive](https://download.qt.io/archive/qt/). The build uses Qt Core, GUI, Widgets, QML, Quick, Controls, and Multimedia. Qt Multimedia includes [FFmpeg under its applicable license](https://doc.qt.io/qt-6/qtmultimedia-attribution-ffmpeg.html).
- SQLite is [public domain](https://sqlite.org/copyright.html). APSW is under the [zlib license](https://github.com/rogerbinns/apsw/blob/master/LICENSE). sqlite-vec is available under [MIT or Apache 2.0](https://github.com/asg017/sqlite-vec/tree/v0.1.9).
- Model weights and heavyweight inference engines are installed independently. See each model card for model-specific terms before downloading or redistribution.
