# Explicit lossy image import

`import-image --lossy` creates a **new `.webp` file**, leaving the original file
untouched. Ordinary filesystem writes and `put` preserve exact bytes. WebP bytes
are then stored by the same chunked, lossless storage engine as every other file.
Reads do not re-encode the image. The destination must not already exist.

## Supported inputs and limits

- Static PNG, JPEG and WebP; detection is by file contents.
- Eight-bit RGB, RGBA, L and LA. Grayscale is expanded to RGB; grayscale with an
  embedded ICC profile is refused because a gray profile cannot simply label
  the expanded RGB pixels.
- Palette, CMYK, HDR/high-precision, animated and multiframe images are refused.
  The PNG IHDR precision is checked explicitly because decoding a 16-bit RGB PNG
  can otherwise silently present eight-bit RGB pixels to the application.
- At most 128 MiB of compressed source, 24 million pixels and 16383 pixels in
  either dimension. These are input limits, not a promise of a fixed process RSS.
  Pillow and libwebp may allocate several decoded-image buffers.
- Original and encoded streams spill to temporary files beyond 8 MiB each.
  Sources must be regular files. A changing source is refused if its size,
  modification time or change time differs during the read.

## What changes

WebP uses `lossless=False`, an integer quality from 0 to 100 (default 80), and
encoder method 6. **Quality 100 is still lossy.** The number is an encoder
setting and is not a guaranteed perceptual quality score. RGB changes can include
chroma detail; the importer does not measure perceptual error or enforce a
maximum error threshold.

Alpha uses quality 100 and is verified sample for sample after decoding the
result. The dimensions are checked too. The `exact=True` encoder option avoids
an intentional discard of transparent RGB values, but RGB remains lossy.

EXIF, ICC and XMP payloads are copied and verified after encoding. The WebP
container may omit the JPEG-style EXIF prefix; the payload is checked without
that prefix. Pixels are not rotated: the original EXIF orientation is retained.
This preserves metadata such as embedded location data as well. PNG text and
other format-specific fields are not generally portable; their keys are listed
in provenance as not copied. Color profiles are preserved, not converted.

## Result and provenance

The command reports source and output sizes and SHA-256 hashes, saved bytes,
whether the result expanded, and a source-retained flag. The stored provenance
also contains dimensions, modes, quality, alpha verification, metadata policy,
and Pillow/libwebp versions. Codec savings are separate from filesystem overhead
and chunk compression/deduplication. A small or already-compressed input can
become larger; the command reports that and still retains the source.

The provenance is stored in `user.condensefs.provenance`. An ordinary nonempty
write or a size-changing truncate removes it, so an edited file does not retain
a misleading original output hash.

The command is offline while the store is unmounted. It does not replace the
original, create a hidden original copy, or automatically repeat lossy conversion
on subsequent writes. Explicitly importing a previously lossy image will cause
another encoding generation, so original archival media should be retained when
that matters to the user.

## Primary reference

[Pillow's WebP documentation](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html#webp)
defines quality, alpha quality, encoder effort, metadata support and frame
handling. The implementation additionally verifies its own output before
publishing it into the filesystem.
