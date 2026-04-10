import re


def normalize(text):
    """
    The 'Nuclear' Normalization:
    1. Removes LaTeX braces: {A} -> A
    2. Removes LaTeX commands: \textit{RNA} -> RNA
    3. Removes all non-alphanumeric characters and lowercases.
    """
    if not text:
        return ""
    # Step 1: Remove LaTeX commands but keep the argument: \textit{RNA} -> RNA
    text2 = re.sub(r'\\\w+\{(.*?)\}', r'\1', text)

    # Step 2: Remove protection braces: {A} -> A, {RNA} -> RNA
    # This regex finds { followed by text followed by } and replaces it with just the text
    text3 = re.sub(r'\{+(.*?)\}+', r'\1', text2)

    # Step 3: Remove all non-alphanumeric characters and lowercase
    text4 = re.sub(r'[^a-zA-Z0-9]', '', text3).lower()

    return text4

def get_title(block):
    if 'title' in block.lower():
        # Split the entry into lines to find the title line
        for line in block.splitlines():
            if re.search(r'^\s*title\s*=', line, re.IGNORECASE):
                # Extract everything after the '='
                content = line.split('=', 1)[1].strip()
                # Remove the starting { or "
                start_char = content[0]
                end_char = '}' if start_char == '{' else '"'

                # Extract content between the outer-most delimiters
                # This handles internal braces by looking for the last occurrence of the end_char
                # that is followed by a comma or is at the very end of the string
                title_raw = content[1:content.rfind(end_char)]
                title = title_raw.strip()
    else:
        return ""
    return title

def parse_bib(filename):
    with open(filename, 'r', encoding='utf-8') as f:
        content = f.read()
    entries = []
    # Split by @ entries
    blocks = [b for b in re.split(r'\n@', content) if b.strip()]
    for block in blocks:
        if not block.startswith('@'):
            block = '@' + block

        key_match = re.search(r'@\w+\s*\{\s*([^,]+),', block)
        # title_match = re.search(r'title\s*=\s*[\{\"](.+?)[\}\"]', block, re.IGNORECASE | re.DOTALL)
        # title_match = re.search(r'title\s*=\s*([\{"])(.*?)(?:\1|\}(?=\s*[,\n]))', block, re.IGNORECASE | re.DOTALL)

        if key_match:
            key = key_match.group(1).strip()
            # raw_title = title_match.group(1).replace('\n', ' ') if title_match else ""
            raw_title  = get_title(block)
            normalized_title = normalize(raw_title)

            if "unimol" in key or "zhouUnimolUniversal3d2023" in key:
            # if "unimol" in key or "mol" in raw_title:

                a = 1
                norm_title = normalize(raw_title)
                raw = block.strip()
                a=1

            # We strip the raw title string of internal newlines/excess spaces before normalizing
            entries.append({
                'key': key_match.group(1).strip(),
                'norm_title': normalize(raw_title),
                'raw': block.strip()
            })
    return entries


# Load files
zotero_entries = parse_bib('zotero_ground_truth.bib')
extra_entries = parse_bib('bibliography.bib')

corrected_extra = []
missing_from_zotero = []

print("Starting Title-based cleanup...")

for extra in extra_entries:
    found_match = False

    # We only try to match if the extra_bib entry actually has a title
    if extra['norm_title']:

        for zotero in zotero_entries:
            if "uni" in extra['norm_title']:
                if "uni" in zotero['norm_title']:
                    a = 1
            if extra['norm_title'] == zotero['norm_title']:
                # MATCH! Swap Zotero metadata into the entry, keeping the extra_bib key
                # We replace the first instance of the key in the Zotero block
                new_entry = re.sub(re.escape(zotero['key']), extra['key'], zotero['raw'], count=1)
                corrected_extra.append(new_entry)
                found_match = True
                print(f"Corrected: {extra['key']}")
                break

    if not found_match:
        # Keep original if no title match found
        corrected_extra.append(extra['raw'])
        missing_from_zotero.append(extra['raw'])

# Write final files
with open('extra_bib_corrected.bib', 'w', encoding='utf-8') as f:
    f.write("\n\n".join(corrected_extra))

with open('missing_from_zotero.bib', 'w', encoding='utf-8') as f:
    f.write("\n\n".join(missing_from_zotero))

print(f"\nFinished! Corrected file saved. {len(missing_from_zotero)} items were not found in Zotero.")
