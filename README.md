## Bib handler and abbreviator

Small repo to manage messed up citations, and to abbreviate them even without DOI or consistent journal names or capitalization.

The first script `clean_against_ref.py` expects a "clean" bib file, and another "extra.bib" that has defined keys. 
This is useful if one has started a project, but has a cleaner, maintained version of their bib file (for instance in Zotero). 
This will also dump potentially missing cites in a file so they can easily be added to Zotero.

The second script `journal_extracter.py` is just a simple way to get all the unique journal in your citations and dumps a .txt file.

Finally, the last script abbreviates journal based on a mapping. To produce the fuzzy mapping, just feed the contents of the txt file into Gemini ;)
Then, run `abbreviate.py` 