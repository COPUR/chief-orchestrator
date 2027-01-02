# Re-extraction note (Engineering Lead, 25 Dec 2026)
The .docx files are the owner's originals (12:11-12:13 TSİ). The .v4.txt files are an earlier text extraction.
reextracted/*.reextracted.md was produced from word/document.xml of each .docx: one line per Word paragraph; Word heading styles rendered as #/## and Word bullet lists (w:numPr) rendered as "- ". No text was added or changed.
Comparison with .v4.txt: identical paragraph text for 00, 10, 20, 30 and 40. For sync-ai-rules the .docx itself lost shell text (lines 7, 14, 15 of the .v4.txt keep more: "$CURSOR_DIR/00-core-governance.mdc">"$CLAUDE_ROOT"" and the for/awk loop bodies), so sync-ai-rules.v4.txt is the more complete text of that script.
Losses already present in the .docx (not recoverable from it): markdown markers (**, backticks), the "**" prefix of globs (globs read "/*.java" instead of "**/*.java"), YAML front-matter line breaks and "---" fences, and in sync-ai-rules several "$" variable prefixes and code line breaks.
