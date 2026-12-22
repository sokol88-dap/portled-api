# ADR-0024: The extractor owns every check against the source, and the API never interprets document text

- **Status:** Accepted, 2026-12-22
- **Spec:** [§6 From original file to draft](../../portfolio-ledger-spec-en.md#from-original-file-to-draft), item 4, as revised in spec v1.5
- **Amends:** [ADR-0019](0019-document-extraction-service.md). Its consequence "Validation runs twice by design" no longer holds, and neither does its rule that the API repeats the source checks on the stored excerpts. Everything else in it is unchanged.

## Context

[ADR-0019](0019-document-extraction-service.md) had the API repeat the extractor's excerpt checks, because it never trusts the extractor's verdicts. Steps 3.6 and 3.6.1 built that. The API re-parsed every excerpt with the document's own number and date conventions, placed values in columns and stored cells, and matched types, fees and withholdings against lists of English and Russian words.

That put knowledge of documents in the wrong service:
- **It fails on supported documents.** Georgian statements are supported input, but the API had no Georgian words. A correct Georgian fee got a false, blocking `fee_mismatch`, and correct Georgian interest a false `classification_unverified`.
- **It doesn't end.** Each new language, layout or way to write a number needs an API change. The final review of step 3.6.1 left six more findings of that kind open.
- **It duplicates the harder half of the extractor.** The extractor has the original, the image, the layout and a model to ask again. The API has only excerpts.

## Decision

**The extractor owns every check that needs knowledge of the document:** its language and words, its number and date formats, what its columns mean, its stored cell values and its layout. It verifies every value it sends against the source, in any language ([extractor-requirements.md](../extractor-requirements.md#source-validation)).

**The API never interprets document text.** It stores fragments, cells, excerpts and conventions, and shows them to the owner. It validates only the contract's structured data ([import-pipeline.md](../import-pipeline.md#validation-checks)):
- bounds: numbers its columns can hold, real dates, and ISO 4217 currencies that agree with their context, without the codes `XXX` and `XTS`, which name none
- consistency: a negative amount isn't incoming, and a type that moves money one way only has that direction
- citations: each material field, the direction and the components included, has a citation whose excerpt occurs in a cited fragment, compared character for character, with no parsing
- arithmetic: opening balance plus movements equals closing balance, and an income's gross less its deductions equals its net

**The API still decides.** It alone raises these issues, moves a job to `review` and posts what the owner commits. The extractor's issues are stored as reported, and they replace no check of the API.

**The API never fills a gap.** An operation without a `direction` is not counted, and its section has insufficient data. The API doesn't infer a direction from a sign, a column or a word.

**Contract 1.1** states this split. It changes no schema and nothing on the wire.

## Consequences

- A document in a new language or layout needs no API change. The same structured item gets the same issues, whatever language its excerpt is in.
- **The cost: there is no second reading of the source.** If the extractor misses a value the model invented, only reconciliation or the owner's review can catch it. Reconciliation catches a wrong amount, direction or currency only in a section that states both balances. It never catches a wrong date, type or term. The citation check proves that an excerpt is real, not that it says what the item claims. The owner sees the excerpt beside each value.
- The extractor's own tests and its evaluation carry more weight. They are the only automated proof that values match their sources.
- `amount_not_in_excerpt`, `date_not_in_excerpt`, `currency_not_in_excerpt`, `classification_unverified` and `fee_mismatch` are gone. `invalid_value` is new. Items stored before this change keep the issues they have.
- The two services still share no code. The cases that steps 3.6 and 3.6.1 tested are reference cases for the extractor, at commit `a0ab25b`.

## Alternatives considered

- **Add Georgian words to the API.** It fixes one language, and leaves every layout and number format to be handled twice.
- **Send the document's vocabulary in the contract,** so the API could check any language. The API would then check the extractor's reading with the extractor's own words, which proves little, and the contract would grow with every rule.
- **Keep the text checks as warnings.** A false warning on every correct Georgian row teaches the owner to ignore warnings.
- **Share a validation library between the services.** [ADR-0019](0019-document-extraction-service.md) rules out shared packages.
