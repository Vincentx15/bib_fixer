import re

# MASTER MAPPING: ACS-COMPLIANT ABBREVIATIONS
journal_map = {
    "acs medicinal chemistry letters": "ACS Med. Chem. Lett.",
    "acs central science": "ACS Cent. Sci.",
    "acs chemical biology": "ACS Chem. Biol.",
    "accounts of chemical research": "Acc. Chem. Res.",
    "advanced science": "Adv. Sci.",
    "advances in neural information processing systems": "Adv. Neural Inf. Process. Syst.",
    "algorithms for molecular biology": "Algorithms Mol. Biol.",
    "angewandte chemie": "Angew. Chem., Int. Ed.",
    "annual review of pharmacology and toxicology": "Annu. Rev. Pharmacol. Toxicol.",
    "artificial intelligence chemistry": "Artif. Intell. Chem.",
    "bmc bioinformatics": "BMC Bioinf.",
    "bmc genomics": "BMC Genomics",
    "biorxiv": "bioRxiv",
    "biochimica et biophysica acta (bba)-reviews on cancer": "Biochim. Biophys. Acta, Rev. Cancer",
    "bioinformatics": "Bioinformatics",
    "biophysical journal": "Biophys. J.",
    "briefings in bioinformatics": "Briefings Bioinf.",
    "british journal of pharmacology": "Br. J. Pharmacol.",
    "ccp4 newsl. protein crystallogr": "CCP4 Newsl. Protein Crystallogr.",
    "cell chemical biology": "Cell Chem. Biol.",
    "chemical science": "Chem. Sci.",
    "chemical society reviews": "Chem. Soc. Rev.",
    "chemical reviews": "Chem. Rev.",
    "chemistry \& biology": "Chem. Biol.",
    "cold spring harbor perspectives in biology": "Cold Spring Harbor Perspect. Biol.",
    "communications chemistry": "Commun. Chem.",
    "computational biology and chemistry": "Comput. Biol. Chem.",
    "current opinion in structural biology": "Curr. Opin. Struct. Biol.",
    "current opinion in chemical biology": "Curr. Opin. Chem. Biol.",
    "drug discovery today": "Drug Discovery Today",
    "expert opinion on drug discovery": "Expert Opin. Drug Discovery",
    "f1000research": "F1000Research",
    "frontiers in pharmacology": "Front. Pharmacol.",
    "future generation computer systems": "Future Gener. Comput. Syst.",
    "ieee journal of biomedical and health informatics": "IEEE J. Biomed. Health Inf.",
    "international journal of biological macromolecules": "Int. J. Biol. Macromol.",
    "iscience": "iScience",
    "journal of chemical information and modeling": "J. Chem. Inf. Model.",
    "journal of chemical theory and computation": "J. Chem. Theory Comput.",
    "journal of cheminformatics": "J. Cheminform.",
    "journal of computer-aided molecular design": "J. Comput.-Aided Mol. Des.",
    "journal of molecular biology": "J. Mol. Biol.",
    "journal of the royal society interface": "J. R. Soc. Interface",
    "journal of chemical information and computer sciences": "J. Chem. Inf. Comput. Sci.",
    "journal of computational chemistry": "J. Comput. Chem.",
    "journal of medicinal chemistry": "J. Med. Chem.",
    "journal of the american chemical society": "J. Am. Chem. Soc.",
    "medcomm": "MedComm",
    "methods": "Methods",
    "molecular genetics and genomics": "Mol. Genet. Genomics",
    "molecular informatics": "Mol. Inf.",
    "molecular therapy nucleic acids": "Mol. Ther. Nucleic Acids",
    "nar genomics and bioinformatics": "NAR Genomics Bioinf.",
    "nature": "Nature",
    "nature biotechnology": "Nat. Biotechnol.",
    "nature chemical biology": "Nat. Chem. Biol.",
    "nature communications": "Nat. Commun.",
    "nature computational science": "Nat. Comput. Sci.",
    "nature machine intelligence": "Nat. Mach. Intell.",
    "nature methods": "Nat. Methods",
    "nature reviews chemistry": "Nat. Rev. Chem.",
    "nature reviews drug discovery": "Nat. Rev. Drug Discovery",
    "nature protocols": "Nat. Protoc.",
    "nucleic acids research": "Nucleic Acids Res.",
    "oncotarget": "Oncotarget",
    "plos computational biology": "PLoS Comput. Biol.",
    "plos one": "PLoS One",
    "proceedings of the national academy of sciences": "Proc. Natl. Acad. Sci. U. S. A.",
    "proteins: structure, function, and bioinformatics": "Proteins: Struct., Funct., Bioinf.",
    "qrb discovery": "QRB Discovery",
    "quarterly reviews of biophysics": "Q. Rev. Biophys.",
    "rna 3d structure analysis and prediction": "RNA 3D Struct. Anal. Predict.",
    "rna biology": "RNA Biol.",
    "rsc chemical biology": "RSC Chem. Biol.",
    "rsc medicinal chemistry": "RSC Med. Chem.",
    "rna": "RNA",
    "slas discovery: advancing the science of drug discovery": "SLAS Discovery",
    "slas discovery": "SLAS Discovery",
    "science": "Science",
    "scientific reports": "Sci. Rep.",
    "the journal of physical chemistry b": "J. Phys. Chem. B",
    "wiley interdisciplinary reviews: computational molecular science": "Wiley Interdiscip. Rev.: Comput. Mol. Sci."
}


def finalize_bib(input_file, output_file):
    with open(input_file, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    final_lines = []

    for line in lines:
        new_line = line
        # Identify journal, journaltitle, or booktitle lines
        match = re.search(r'^\s*(journal|journaltitle|booktitle)\s*=\s*[\{"](.+?)[\}"]', line, re.IGNORECASE)

        if match:
            field_name = match.group(1)
            raw_title = match.group(2)

            # Clean and Lowercase for comparison
            # Removes {}, newlines, and excess spaces
            clean_title = raw_title.replace('{', '').replace('}', '').replace('\n', ' ').strip().lower()
            clean_title = ' '.join(clean_title.split())  # Collapse multiple spaces

            # Handle arXiv separately as it often contains variable IDs
            if "arxiv" in clean_title:
                new_line = f"\t{field_name} = {{arXiv}},\n"
            # Match against our lowercase dictionary
            elif clean_title in journal_map:
                abbrev = journal_map[clean_title]
                new_line = f"\t{field_name} = {{{abbrev}}},\n"
        final_lines.append(new_line)

    with open(output_file, 'w', encoding='utf-8') as f:
        f.writelines(final_lines)

    print(f"Success! {output_file} generated using normalized matching.")


if __name__ == "__main__":
    input_file = "extra_bib_corrected.bib"
    output_file = "final_abbreviated.bib"
    finalize_bib(input_file=input_file, output_file=output_file)
