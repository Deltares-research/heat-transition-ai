-- name: coverage_overview
-- description: How many municipalities have at least one linked programme document.
-- use when: Any aggregate is about to be reported. This is the denominator for every other number.
SELECT
    (SELECT count(*) FROM gemeente_nodes)                          AS gemeenten_totaal,
    (SELECT count(DISTINCT gemeente_code) FROM report_gemeente_edges) AS met_programma,
    round(
        100.0 * (SELECT count(DISTINCT gemeente_code) FROM report_gemeente_edges)
              / NULLIF((SELECT count(*) FROM gemeente_nodes), 0), 1
    )                                                               AS dekking_pct;


-- name: province_overview
-- description: Per-province breakdown of how many municipalities have a linked programme document.
-- use when: Asked about regional coverage, or to qualify a national number with its spread.
SELECT
    g.province,
    count(*)                                AS gemeenten_totaal,
    count(DISTINCT e.gemeente_code)         AS met_programma
FROM gemeente_nodes g
LEFT JOIN report_gemeente_edges e ON e.gemeente_code = g.code
GROUP BY g.province
ORDER BY g.province;


-- name: missing_programmes
-- description: Municipalities with no programme document linked at all.
-- use when: Asked which municipalities are missing, or before treating an absence as a negative answer rather than a gap in the corpus.
SELECT g.code, g.name, g.province, g.population
FROM gemeente_nodes g
WHERE NOT EXISTS (
    SELECT 1 FROM report_gemeente_edges e WHERE e.gemeente_code = g.code
)
ORDER BY g.province, g.name;


-- name: find_questions
-- description: Search the question registry by keyword across ids, English and Dutch text. Returns id, section, type and the allowed values for enum/status questions.
-- use when: You need a question_id and do not know it. Always call this (or list_questions) before guessing an id.
SELECT id, section, type, allowed, en, nl
FROM question
-- '%%' not '%': psycopg2 reads a lone % as a placeholder and rejects the query.
WHERE id ILIKE '%%' || $term || '%%'
   OR en ILIKE '%%' || $term || '%%'
   OR nl ILIKE '%%' || $term || '%%'
ORDER BY ord;


-- name: municipality_profile
-- description: CBS demographic profile for one municipality, plus how many programme documents reference it.
-- use when: Asked to describe or summarise a single municipality.
SELECT
    g.*,
    (SELECT count(*) FROM report_gemeente_edges e WHERE e.gemeente_code = g.code) AS n_documenten
FROM gemeente_nodes g
WHERE g.name ILIKE $gemeente;


-- name: reports_for_municipality
-- description: Programme documents linked to one municipality.
-- use when: Resolving which document(s) back a municipality's answers, or before citing a doc_id.
SELECT r.doc_id, r.title, r.language
FROM report_nodes r
JOIN report_gemeente_edges e ON e.doc_id = r.doc_id
JOIN gemeente_nodes g ON g.code = e.gemeente_code
WHERE g.name ILIKE $gemeente
ORDER BY r.title;


-- name: answers_for_question
-- description: Extracted answers to one question (by concept_id), across municipalities whose name matches a pattern.
-- use when: Asked what municipalities say about a specific topic. Pass '%' for gemeente to cover all municipalities.
SELECT
    g.name AS gemeente, g.province, ca.answer, ca.section,
    r.doc_id, r.title AS doc_title, c.heading_path
FROM chunk_answer_nodes ca
JOIN answer_chunk_edges ace ON ace.answer_id = ca.id
JOIN chunk_nodes c          ON c.id = ace.chunk_id
JOIN chunk_gemeente_edges cge ON cge.chunk_id = c.id
JOIN gemeente_nodes g        ON g.code = cge.gemeente_code
JOIN chunk_report_edges cre  ON cre.chunk_id = c.id
JOIN report_nodes r          ON r.doc_id = cre.doc_id
WHERE ca.concept_id = $question_id
  AND g.name ILIKE $gemeente
ORDER BY g.name;


-- name: search_quotes
-- description: Full-text search across programme chunk text.
-- use when: Asked about a term that has no question_id of its own. Returns matching passages, not a survey of every programme — say so when reporting the result. Pass '%' for gemeente to cover all municipalities.
SELECT
    g.name AS gemeente, r.doc_id, r.title AS doc_title, c.heading_path,
    left(c.text, 500) AS snippet
FROM chunk_nodes c
JOIN chunk_report_edges cre        ON cre.chunk_id = c.id
JOIN report_nodes r                ON r.doc_id = cre.doc_id
-- LEFT, as in similar_chunks: national and advisory reports belong to no
-- municipality, and an inner join would hide them from every search.
LEFT JOIN chunk_gemeente_edges cge ON cge.chunk_id = c.id
LEFT JOIN gemeente_nodes g         ON g.code = cge.gemeente_code
-- '%%' not '%': psycopg2 reads a lone % as a placeholder and rejects the query.
WHERE c.text ILIKE '%%' || $term || '%%'
  AND coalesce(g.name, '') ILIKE $gemeente
ORDER BY g.name
LIMIT 200;


-- name: top_chunks
-- description: The Dutch chunks closest to a query embedding, corpus-wide, with their full text. Joins only the document edge, so it is unaffected by whether chunks are linked to a municipality.
-- use when: Fixed-pipeline retrieval — embed the question, take the top K passages, answer from them. For filtered or agent-driven search use similar_chunks instead.
SELECT
    c.id AS chunk_id, r.doc_id, r.title AS doc_title, c.heading_path, c.text,
    cosine_similarity(c.embedding, $embedding::double precision[]) AS similarity
FROM chunk_nodes c
JOIN chunk_report_edges cre ON cre.chunk_id = c.id
JOIN report_nodes r         ON r.doc_id = cre.doc_id
-- Source language only: the English rendering of a passage sits close to the
-- Dutch one in embedding space, so without this both copies crowd the top K.
-- An English question still matches Dutch chunks (the embeddings are cross-
-- lingual); only the answer gets written in the user's language.
WHERE c.embedding IS NOT NULL
  AND c.language = 'nl'
ORDER BY similarity DESC
LIMIT $limit;


-- name: similar_chunks
-- description: Semantic search over programme chunk text, ranked by cosine similarity to a query embedding (same model/dimensions as src/embedding).
-- use when: Asked something a keyword search (search_quotes) would miss because the wording differs from the source text. Pass '%' for gemeente and language to cover everything.
SELECT
    g.name AS gemeente, r.doc_id, r.title AS doc_title, c.id AS chunk_id,
    c.heading_path,
    left(c.text, 500) AS snippet,
    -- psycopg2 adapts a Python float list to numeric[], which does not match
    -- cosine_similarity(double precision[], double precision[]).
    cosine_similarity(c.embedding, $embedding::double precision[]) AS similarity
FROM chunk_nodes c
JOIN chunk_report_edges cre        ON cre.chunk_id = c.id
JOIN report_nodes r                ON r.doc_id = cre.doc_id
-- LEFT, not INNER: a chunk always belongs to a document but only sometimes to
-- a municipality. National and advisory reports have no gemeente at all, and
-- an inner join would hide them from every search.
LEFT JOIN chunk_gemeente_edges cge ON cge.chunk_id = c.id
LEFT JOIN gemeente_nodes g         ON g.code = cge.gemeente_code
WHERE c.embedding IS NOT NULL
  -- coalesce so an unlinked chunk still matches the '%' wildcard: NULL ILIKE
  -- '%' is NULL rather than true, which would drop exactly the rows the LEFT
  -- JOIN above is there to keep. A real name still excludes them, as intended.
  AND coalesce(g.name, '') ILIKE $gemeente
  AND c.language ILIKE $language
ORDER BY similarity DESC
LIMIT $limit;


-- name: similar_chunks_in_document
-- description: Semantic search restricted to one programme document's chunks, ranked by cosine similarity to a query embedding.
-- use when: You already have a doc_id (e.g. from reports_for_municipality) and want the passages in that one report closest to a topic, rather than searching the whole corpus.
SELECT
    c.heading_path,
    left(c.text, 500) AS snippet,
    -- psycopg2 adapts a Python float list to numeric[], which does not match
    -- cosine_similarity(double precision[], double precision[]).
    cosine_similarity(c.embedding, $embedding::double precision[]) AS similarity
FROM chunk_nodes c
JOIN chunk_report_edges cre ON cre.chunk_id = c.id
WHERE cre.doc_id = $doc_id
  AND c.embedding IS NOT NULL
ORDER BY similarity DESC
LIMIT $limit;


-- name: shared_documents
-- description: Programme documents that cover more than one municipality.
-- use when: Before reporting any count across several municipalities. Municipalities sharing a document are not independent observations.
SELECT
    r.doc_id, r.title,
    count(*)                               AS n_gemeenten,
    array_agg(g.name ORDER BY g.name)      AS gemeenten
FROM report_gemeente_edges e
JOIN report_nodes r    ON r.doc_id = e.doc_id
JOIN gemeente_nodes g  ON g.code = e.gemeente_code
GROUP BY r.doc_id, r.title
HAVING count(*) > 1
ORDER BY n_gemeenten DESC;
