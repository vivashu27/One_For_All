//! Tantivy search index for shared graphs. Derived from SQLite and rebuilt at start-up,
//! so losing or corrupting it never loses data.
use std::path::Path;
use std::sync::Mutex;
use tantivy::collector::TopDocs;
use tantivy::query::{BooleanQuery, Occur, Query, QueryParser, TermQuery};
use tantivy::schema::{Field, IndexRecordOption, Schema, TextFieldIndexing, TextOptions, Value, STORED, STRING};
use tantivy::{doc, Index, IndexReader, IndexWriter, ReloadPolicy, TantivyDocument, Term};

pub struct Search {
    index: Index,
    reader: IndexReader,
    writer: Mutex<IndexWriter>,
    key: Field,
    graph: Field,
    slug: Field,
    title: Field,
    tags: Field,
    summary: Field,
    body: Field,
}

pub struct Doc<'a> {
    pub graph: &'a str,
    pub slug: &'a str,
    pub title: &'a str,
    pub tags: &'a str,
    pub summary: &'a str,
    pub body: &'a str,
}

fn key(graph: &str, slug: &str) -> String {
    format!("{graph}/{slug}")
}

impl Search {
    /// Open (or recreate) the index in dir, emptied: the caller refills it from SQLite.
    pub fn open(dir: &Path) -> tantivy::Result<Search> {
        let _ = std::fs::remove_dir_all(dir); // derived data: always rebuilt, so a bad index can't block start-up
        std::fs::create_dir_all(dir)?;
        let mut sb = Schema::builder();
        let text = TextOptions::default().set_indexing_options(
            TextFieldIndexing::default().set_tokenizer("en_stem")
                .set_index_option(IndexRecordOption::WithFreqsAndPositions));
        let key = sb.add_text_field("key", STRING);
        let graph = sb.add_text_field("graph", STRING);
        let slug = sb.add_text_field("slug", STRING | STORED);
        let title = sb.add_text_field("title", text.clone());
        let tags = sb.add_text_field("tags", text.clone());
        let summary = sb.add_text_field("summary", text.clone());
        let body = sb.add_text_field("body", text);
        let index = Index::create_in_dir(dir, sb.build())?;
        let reader = index.reader_builder().reload_policy(ReloadPolicy::Manual).try_into()?;
        let writer = Mutex::new(index.writer(50_000_000)?);
        Ok(Search { index, reader, writer, key, graph, slug, title, tags, summary, body })
    }

    /// Replace (or with doc None, remove) one node, then make it searchable at once.
    pub fn put(&self, graph: &str, slug: &str, d: Option<Doc>) -> tantivy::Result<()> {
        let mut w = self.writer.lock().unwrap();
        w.delete_term(Term::from_field_text(self.key, &key(graph, slug)));
        if let Some(d) = d {
            self.add(&w, d)?;
        }
        w.commit()?;
        self.reader.reload()
    }

    fn add(&self, w: &IndexWriter, d: Doc) -> tantivy::Result<()> {
        w.add_document(doc!(
            self.key => key(d.graph, d.slug), self.graph => d.graph, self.slug => d.slug,
            self.title => d.title, self.tags => d.tags, self.summary => d.summary, self.body => d.body,
        ))?;
        Ok(())
    }

    /// Bulk load at start-up or after a graph rename/import.
    pub fn put_many(&self, graph_to_clear: Option<&str>, docs: Vec<Doc>) -> tantivy::Result<()> {
        let mut w = self.writer.lock().unwrap();
        if let Some(g) = graph_to_clear {
            w.delete_term(Term::from_field_text(self.graph, g));
        }
        for d in docs {
            w.delete_term(Term::from_field_text(self.key, &key(d.graph, d.slug)));
            self.add(&w, d)?;
        }
        w.commit()?;
        self.reader.reload()
    }

    /// (slug, BM25 score) in one graph. Field weights mirror kb.py relevance(): title 5, tags 4, summary 2, body 1.
    pub fn query(&self, graph: &str, terms: &str, limit: usize) -> tantivy::Result<Vec<(String, f32)>> {
        let mut qp = QueryParser::for_index(&self.index, vec![self.title, self.tags, self.summary, self.body]);
        qp.set_field_boost(self.title, 5.0);
        qp.set_field_boost(self.tags, 4.0);
        qp.set_field_boost(self.summary, 2.0);
        // only plain words reach the parser, so query syntax in a prompt can't error or widen the search
        let clean: Vec<String> = terms.to_lowercase().split(|c: char| !c.is_ascii_alphanumeric())
            .filter(|t| t.len() >= 2).map(String::from).collect();
        if clean.is_empty() {
            return Ok(vec![]);
        }
        let (words, _) = qp.parse_query_lenient(&clean.join(" "));
        let in_graph: Box<dyn Query> = Box::new(TermQuery::new(
            Term::from_field_text(self.graph, graph), IndexRecordOption::Basic));
        let q = BooleanQuery::new(vec![(Occur::Must, in_graph), (Occur::Must, words)]);
        let s = self.reader.searcher();
        let mut out = vec![];
        for (score, addr) in s.search(&q, &TopDocs::with_limit(limit).order_by_score())? {
            let d: TantivyDocument = s.doc(addr)?;
            if let Some(slug) = d.get_first(self.slug).and_then(|v| v.as_str()) {
                out.push((slug.to_string(), score));
            }
        }
        Ok(out)
    }
}
