# write_pdf fixtures

PDFs made with Ghostscript 10.02.1 (not by pypdf or WeasyPrint, the libraries under test), from the
PostScript below. Each page shows one line of Helvetica text, so the tests can tell pages apart by
their text.

| File | Size | Pages | Text |
|---|---|---|---|
| `four-pages.pdf` | Letter | 4 | "Original page 0" to "Original page 3" |
| `two-pages-a5.pdf` | A5 | 2 | "Source page 0", "Source page 1" |
| `encrypted.pdf` | Letter | 1 | "Locked page 0"; user password `user-secret`, owner password `owner-secret` (RC4 128-bit, R3) |

`four-pages.pdf` keeps its page tree uncompressed, so a test can rewrite `/Count 4` to check that a
false page count does not matter.

## Sources

`four.ps`:

```postscript
%!PS
/Helvetica findfont 28 scalefont setfont
0 1 3 { /n exch def 72 700 moveto (Original page ) show n 3 string cvs show showpage } for
```

`two.ps`:

```postscript
%!PS
/Helvetica findfont 24 scalefont setfont
0 1 1 { /n exch def 50 500 moveto (Source page ) show n 3 string cvs show showpage } for
```

`locked.ps`:

```postscript
%!PS
/Helvetica findfont 24 scalefont setfont
72 700 moveto (Locked page 0) show showpage
```

## Commands

```sh
gs -q -dSAFER -dBATCH -dNOPAUSE -sDEVICE=pdfwrite -sPAPERSIZE=letter -dFIXEDMEDIA -sOutputFile=four-pages.pdf four.ps
gs -q -dSAFER -dBATCH -dNOPAUSE -sDEVICE=pdfwrite -sPAPERSIZE=a5 -dFIXEDMEDIA -sOutputFile=two-pages-a5.pdf two.ps
gs -q -dSAFER -dBATCH -dNOPAUSE -sDEVICE=pdfwrite -sPAPERSIZE=letter -dFIXEDMEDIA \
   -sOwnerPassword=owner-secret -sUserPassword=user-secret -dEncryptionR=3 -dKeyLength=128 \
   -sOutputFile=encrypted.pdf locked.ps
```

The tests also use `../images/testcard.png` (320 x 240), described in that folder's README.
