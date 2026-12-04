#!/usr/bin/env python3
"""Converte um arquivo HTML em um header C com um array de bytes."""
import sys

src, dst = sys.argv[1], sys.argv[2]
data = open(src, "rb").read()

lines = []
for i in range(0, len(data), 16):
    lines.append("  " + ", ".join(f"0x{b:02x}" for b in data[i:i + 16]) + ",")

import os
os.makedirs(os.path.dirname(dst), exist_ok=True)
with open(dst, "w") as f:
    f.write("// Gerado automaticamente a partir de web/index.html. Nao edite.\n")
    f.write("#pragma once\n#include <stddef.h>\n")
    f.write("static const unsigned char index_html[] = {\n")
    f.write("\n".join(lines))
    f.write("\n};\n")
    f.write(f"static const size_t index_html_len = {len(data)};\n")
