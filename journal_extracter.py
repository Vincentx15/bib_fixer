import re

input_file = "extra_bib_corrected.bib"
output_file = "unique_journals.txt"


def extract_unique_journals():
    unique_journals = set()

    with open(input_file, 'r', encoding='utf-8') as f:
        content = f.read()

    # Find all journal or journaltitle fields
    # This captures the content between the first { or " and the last } or "
    pattern = re.compile(r'^\s*(?:journal|journaltitle)\s*=\s*[\{"](.+?)[\}"]', re.IGNORECASE | re.MULTILINE)

    matches = pattern.findall(content)

    for name in matches:
        # Clean up any internal LaTeX braces or newlines
        clean_name = name.replace('{', '').replace('}', '').replace('\n', ' ').strip()
        # Remove multiple spaces
        clean_name = ' '.join(clean_name.split())
        unique_journals.add(clean_name)

    # Sort alphabetically for easier review
    sorted_journals = sorted(list(unique_journals))

    with open(output_file, 'w', encoding='utf-8') as f:
        for j in sorted_journals:
            f.write(f"{j}\n")

    print(f"Extraction complete! Found {len(sorted_journals)} unique journal names.")
    print(f"Check the list in: {output_file}")


if __name__ == "__main__":
    extract_unique_journals()