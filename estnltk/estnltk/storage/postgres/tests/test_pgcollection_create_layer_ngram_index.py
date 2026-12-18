"""Test pgcollection's create_layer_ngram_index functionality: creating
ngram index for detached / fragmented layers that already contain data.

Requires ~/.pgpass file with database connection settings to `test_db` database.
Schema/table creation and read/write rights are required.

Code created by Claude Opus 5.5 (2026-12-18).
"""
import random
import re
import unittest

from psycopg2.sql import SQL

from estnltk_core import Layer
from estnltk_core.taggers import Tagger
from estnltk_core.taggers import Retagger
from estnltk import Text
from estnltk.storage.postgres import PgCollectionException
from estnltk.storage.postgres import PostgresStorage
from estnltk.storage.postgres import LayerNgramQuery
from estnltk.storage.postgres import delete_schema
from estnltk.storage.postgres import layer_ngrams_table_name
from estnltk.storage.postgres import layer_ngrams_table_identifier
from estnltk.storage.postgres import layer_ngrams_table_exists
from estnltk.storage.postgres import get_index_name_hash
from estnltk.storage.postgres import index_exists

def get_random_collection_name():
    return 'collection_{}'.format(random.randint(1, 1000000))

TEXTS = ['Esimene lause on siin .',
         'Teine lause on ka .',
         'a b',
         'Kolmas lause on veidi pikem kui teised laused .',
         '',
         'Viies tekst on lühike .',
         'Kuues ja viimane lause on siin .']

class TokenTagger(Tagger):
    """Tags whitespace-separated tokens. Optionally only tokens of minimum length."""
    def __init__(self, output_layer='tokens', min_length=1):
        self.conf_param = ['min_length']
        self.input_layers = []
        self.output_layer = output_layer
        self.output_attributes = ('form', 'lower', 'length')
        self.min_length = min_length

    def _make_layer_template(self):
        return Layer(name=self.output_layer, attributes=self.output_attributes, text_object=None)

    def _make_layer(self, text, layers, status):
        layer = self._make_layer_template()
        layer.text_object = text
        for m in re.finditer(r'\S{%d,}' % self.min_length, text.text):
            layer.add_annotation((m.start(), m.end()), form=m.group(0), lower=m.group(0).lower(),
                                 length=len(m.group(0)))
        return layer

class UpperRetagger(Retagger):
    """Adds attribute 'upper' to tokens layer."""
    def __init__(self, layer='tokens'):
        self.conf_param = []
        self.input_layers = [layer]
        self.output_layer = layer
        self.output_attributes = ('form', 'lower', 'length', 'upper')

    def _change_layer(self, text, layers, status):
        layer = layers[self.output_layer]
        if 'upper' not in layer.attributes:
            layer.attributes += ('upper',)
        for span in layer:
            for annotation in span.annotations:
                annotation['upper'] = annotation['form'].upper()

class TestCreateLayerNgramIndex(unittest.TestCase):

    def setUp(self):
        schema = "test_create_layer_ngram_index"
        self.storage = PostgresStorage(pgpass_file='~/.pgpass', schema=schema, dbname='test_db',
                                       create_schema_if_missing=True)

    def tearDown(self):
        delete_schema(self.storage)
        self.storage.close()

    def _make_collection(self):
        collection = self.storage.add_collection(get_random_collection_name())
        with collection.insert() as collection_insert:
            for t in TEXTS:
                collection_insert(Text(t))
        return collection

    def _ngram_rows(self, collection, layer_name):
        """Returns ngram table content as a dict: id -> (other structural values, sorted ngram arrays)."""
        table_id = layer_ngrams_table_identifier(self.storage, collection.name, layer_name)
        with self.storage.conn.cursor() as cur:
            cur.execute(SQL('SELECT * FROM {} ORDER BY id').format(table_id))
            columns = [d[0] for d in cur.description]
            rows = cur.fetchall()
        self.storage.conn.commit()
        result = {}
        for row in rows:
            record = dict(zip(columns, row))
            key = record.pop('id')
            result[key] = {k: (sorted(v) if isinstance(v, list) else v) for k, v in record.items()}
        return columns, result

    def _ngram_query_ids(self, collection, layer_name, attribute, query):
        ngram_query = LayerNgramQuery({layer_name: {attribute: query}})
        return sorted(text_id for text_id, _ in collection.select(query=ngram_query, layers=[layer_name]))

    def test_create_ngram_index_for_detached_layer(self):
        # Reference: ngram index created along with the layer
        reference = self._make_collection()
        reference.create_layer(tagger=TokenTagger(), ngram_index={'lower': 2, 'form': 1})
        # Ngram index created afterwards
        collection = self._make_collection()
        collection.create_layer(tagger=TokenTagger())
        self.assertFalse(collection.has_ngram_index('tokens'))
        collection.create_layer_ngram_index('tokens', ngram_index={'lower': 2, 'form': 1})
        self.assertTrue(collection.has_ngram_index('tokens'))
        ref_columns, ref_rows = self._ngram_rows(reference, 'tokens')
        columns, rows = self._ngram_rows(collection, 'tokens')
        self.assertEqual(columns, ref_columns)
        self.assertEqual(rows, ref_rows)
        self.assertEqual(len(rows), len(TEXTS))
        self.assertEqual(rows[0]['lower'], sorted(['esimene', 'lause', 'on', 'siin', '.', 'esimene-lause',
                                                   'lause-on', 'on-siin', 'siin-.']))
        # ngram queries work
        self.assertEqual(self._ngram_query_ids(collection, 'tokens', 'lower', [('lause', 'on')]), [0, 1, 3, 6])
        self.assertEqual(self._ngram_query_ids(collection, 'tokens', 'lower', [('lause', 'on')]),
                         self._ngram_query_ids(reference, 'tokens', 'lower', [('lause', 'on')]))
        # text_id index exists, but no ngram array index (create_ngram_index=False)
        ngrams_table = layer_ngrams_table_name(collection.name, 'tokens')
        self.assertTrue(index_exists(self.storage, get_index_name_hash('%s__text_id' % ngrams_table)))
        self.assertFalse(index_exists(self.storage, get_index_name_hash('%s_%s' % (ngrams_table, 'lower'))))

    def test_create_ngram_index_for_sparse_detached_layer(self):
        reference = self._make_collection()
        reference.create_layer(tagger=TokenTagger(min_length=5), sparse=True, ngram_index={'lower': 2})
        collection = self._make_collection()
        collection.create_layer(tagger=TokenTagger(min_length=5), sparse=True)
        collection.create_layer_ngram_index('tokens', ngram_index={'lower': 2}, create_ngram_index=True)
        ref_columns, ref_rows = self._ngram_rows(reference, 'tokens')
        columns, rows = self._ngram_rows(collection, 'tokens')
        self.assertEqual(columns, ref_columns)
        self.assertEqual(rows, ref_rows)
        # Rows for all texts (texts with empty layers get empty fingerprints)
        self.assertEqual(len(rows), len(TEXTS))
        self.assertEqual(rows[2]['lower'], [])
        self.assertEqual(self._ngram_query_ids(collection, 'tokens', 'lower', ['lause']), [0, 1, 3, 6])
        # ngram array index has been created
        ngrams_table = layer_ngrams_table_name(collection.name, 'tokens')
        self.assertTrue(index_exists(self.storage, get_index_name_hash('%s_%s' % (ngrams_table, 'lower'))))

    def test_create_ngram_index_after_retagging(self):
        collection = self._make_collection()
        collection.create_layer(tagger=TokenTagger(), ngram_index={'lower': 2})
        collection.retag_layer(UpperRetagger())
        # Retagging deleted the ngram index
        self.assertFalse(collection.has_ngram_index('tokens'))
        # Cannot create the index while the layer is being retagged
        collection.start_retagging(UpperRetagger())
        with self.assertRaises(PgCollectionException):
            collection.create_layer_ngram_index('tokens', ngram_index={'upper': 2})
        collection.abort_retagging('tokens')
        # Create ngram index for the retagged layer
        collection.create_layer_ngram_index('tokens', ngram_index={'upper': 2, 'lower': 2})
        self.assertTrue(collection.has_ngram_index('tokens'))
        self.assertEqual(self._ngram_query_ids(collection, 'tokens', 'upper', [('LAUSE', 'ON')]), [0, 1, 3, 6])
        self.assertEqual(self._ngram_query_ids(collection, 'tokens', 'lower', [('lause', 'on')]), [0, 1, 3, 6])

    def test_create_ngram_index_for_block_created_layer(self):
        collection = self._make_collection()
        tagger = TokenTagger()
        collection.add_layer(tagger.get_layer_template())
        collection.create_layer_block(tagger, (2, 0))
        collection.create_layer_block(tagger, (2, 1))
        collection.create_layer_ngram_index('tokens', ngram_index={'lower': 1})
        columns, rows = self._ngram_rows(collection, 'tokens')
        self.assertEqual(len(rows), len(TEXTS))
        self.assertEqual(self._ngram_query_ids(collection, 'tokens', 'lower', ['viimane']), [6])

    def test_create_ngram_index_for_fragmented_layer(self):
        def make_fragments_mapper(collection):
            def row_mapper(row):
                text_id, text = row[0], row[1]
                tokens = text['tokens']
                fragments = []
                # Split tokens layer into fragments of 2 tokens
                for i in range(0, len(tokens), 2):
                    fragment = Layer('fragments', attributes=('lower',), text_object=text)
                    for span in tokens[i:i+2]:
                        fragment.add_annotation(span.base_span, lower=span.annotations[0]['lower'])
                    fragments.append({'fragment': fragment, 'parent_id': text_id})
                return fragments
            return row_mapper
        template = Layer('fragments', attributes=('lower',))
        # Reference: ngram index created along with the fragmented layer
        reference = self._make_collection()
        reference.create_layer(tagger=TokenTagger())
        reference.create_fragmented_layer(layer_template=template,
                                          data_iterator=reference.select(layers=['tokens']),
                                          row_mapper=make_fragments_mapper(reference),
                                          ngram_index={'lower': 2})
        # Ngram index created afterwards
        collection = self._make_collection()
        collection.create_layer(tagger=TokenTagger())
        collection.create_fragmented_layer(layer_template=template,
                                           data_iterator=collection.select(layers=['tokens']),
                                           row_mapper=make_fragments_mapper(collection))
        self.assertFalse(collection.has_ngram_index('fragments'))
        collection.create_layer_ngram_index('fragments', ngram_index={'lower': 2}, create_ngram_index=True)
        self.assertTrue(collection.has_ngram_index('fragments'))
        ref_columns, ref_rows = self._ngram_rows(reference, 'fragments')
        columns, rows = self._ngram_rows(collection, 'fragments')
        self.assertEqual(columns, ['id', 'parent_id', 'text_id', 'lower'])
        self.assertEqual(columns, ref_columns)
        self.assertEqual(rows, ref_rows)
        expected_fragments = sum((len(t.split()) + 1) // 2 for t in TEXTS)
        self.assertEqual(len(rows), expected_fragments)
        self.assertEqual(rows[0], {'parent_id': 0, 'text_id': 0, 'lower': sorted(['esimene', 'lause', 'esimene-lause'])})
        ngrams_table = layer_ngrams_table_name(collection.name, 'fragments')
        self.assertTrue(index_exists(self.storage, get_index_name_hash('%s_%s' % (ngrams_table, 'lower'))))

    def test_overwrite_and_validation(self):
        collection = self._make_collection()
        collection.create_layer(tagger=TokenTagger(), ngram_index={'lower': 1})
        # Existing index
        with self.assertRaises(PgCollectionException):
            collection.create_layer_ngram_index('tokens', ngram_index={'form': 2})
        # Overwrite
        collection.create_layer_ngram_index('tokens', ngram_index={'form': 2}, overwrite=True)
        columns, rows = self._ngram_rows(collection, 'tokens')
        self.assertEqual(columns, ['id', 'text_id', 'form'])
        self.assertIn('Esimene-lause', rows[0]['form'])
        # add_layer_ngram_index still refuses non-empty layers
        with self.assertRaises(PgCollectionException):
            collection.add_layer_ngram_index('tokens', ngram_index={'lower': 1}, overwrite=True)
        # Invalid arguments / layers
        with self.assertRaises(PgCollectionException):
            collection.create_layer_ngram_index('tokens', ngram_index={'missing_attr': 2}, overwrite=True)
        with self.assertRaises(ValueError):
            collection.create_layer_ngram_index('tokens', ngram_index={}, overwrite=True)
        with self.assertRaises(ValueError):
            collection.create_layer_ngram_index('tokens', ngram_index={'text_id': 2}, overwrite=True)
        with self.assertRaises(PgCollectionException):
            collection.create_layer_ngram_index('missing_layer', ngram_index={'lower': 2})
        # Failure during the creation: the partially filled ngram table is removed
        # (attribute 'length' has integer values, which cannot be joined into ngrams)
        with self.assertRaises(TypeError):
            collection.create_layer_ngram_index('tokens', ngram_index={'length': 2}, overwrite=True,
                                                query_length_limit=1)
        self.assertFalse(layer_ngrams_table_exists(self.storage, collection.name, 'tokens'))
        self.assertFalse(collection.has_ngram_index('tokens'))


if __name__ == '__main__':
    unittest.main()
