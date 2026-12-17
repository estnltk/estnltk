"""Test pgcollection's layer retagging functionality.
Requires ~/.pgpass file with database connection settings to `test_db` database.
Schema/table creation and read/write rights are required.
"""
import random
import re
import unittest

from psycopg2.sql import SQL, Identifier, Literal

from estnltk_core import Layer
from estnltk_core.taggers import Tagger
from estnltk_core.taggers import Retagger
from estnltk import Text
from estnltk import logger
from estnltk.storage import postgres as pg
from estnltk.storage.postgres import PgCollectionException
from estnltk.storage.postgres import PostgresStorage
from estnltk.storage.postgres import RowMapperRecord
from estnltk.storage.postgres import delete_schema
from estnltk.storage.postgres import table_exists
from estnltk.storage.postgres import layer_table_name
from estnltk.storage.postgres import layer_table_identifier
from estnltk.storage.postgres import retagged_layer_table_name
from estnltk.storage.postgres import retagged_layer_table_exists
from estnltk.storage.postgres import retagged_structure_table_exists
from estnltk.storage.postgres import layer_ngrams_table_exists
from estnltk.storage.postgres import count_rows
from estnltk.storage.postgres import get_index_name_hash
from estnltk.storage.postgres import index_exists


def get_random_collection_name():
    return 'collection_{}'.format(random.randint(1, 1000000))


TEXTS = ['Esimene lause on siin.',
         'Teine on ka.',
         'a b',                        # only short tokens
         'Kolmas lause on veidi pikem kui teised.',
         '',                           # no tokens at all
         'Viies tekst.',
         'Kuues ja viimane tekst siin kogumikus.']


class TokenTagger(Tagger):
    """Tags whitespace-separated tokens."""
    def __init__(self, output_layer='tokens'):
        self.conf_param = []
        self.input_layers = []
        self.output_layer = output_layer
        self.output_attributes = ('form',)

    def _make_layer_template(self):
        return Layer(name=self.output_layer, attributes=self.output_attributes, text_object=None)

    def _make_layer(self, text, layers, status):
        layer = self._make_layer_template()
        layer.text_object = text
        for m in re.finditer(r'\S+', text.text):
            layer.add_annotation((m.start(), m.end()), form=m.group(0))
        status['token_count'] = len(layer)
        return layer

class LongTokenTagger(TokenTagger):
    """Tags whitespace-separated tokens that are longer than 4 characters."""
    def _make_layer(self, text, layers, status):
        layer = self._make_layer_template()
        layer.text_object = text
        for m in re.finditer(r'\S{5,}', text.text):
            layer.add_annotation((m.start(), m.end()), form=m.group(0))
        return layer

class EnvelopingTagger(Tagger):
    """Envelopes all tokens of the text into a single span."""
    def __init__(self, input_layer='tokens'):
        self.conf_param = []
        self.input_layers = [input_layer]
        self.output_layer = 'chunks'
        self.output_attributes = ()

    def _make_layer_template(self):
        return Layer(name=self.output_layer, attributes=self.output_attributes,
                     enveloping=self.input_layers[0], text_object=None)

    def _make_layer(self, text, layers, status):
        layer = self._make_layer_template()
        layer.text_object = text
        tokens = layers[self.input_layers[0]]
        if len(tokens) > 0:
            layer.add_annotation([span.base_span for span in tokens])
        return layer


class UpperRetagger(Retagger):
    """Adds attribute 'upper' to tokens layer."""
    def __init__(self, layer='tokens', fail_on_text=None):
        self.conf_param = ['fail_on_text']
        self.input_layers = [layer]
        self.output_layer = layer
        self.output_attributes = ('form', 'upper')
        self.fail_on_text = fail_on_text

    def _change_layer(self, text, layers, status):
        if self.fail_on_text is not None and text.text == self.fail_on_text:
            raise Exception('Simulated failure')
        layer = layers[self.output_layer]
        if 'upper' not in layer.attributes:
            layer.attributes += ('upper',)
        for span in layer:
            for annotation in span.annotations:
                annotation['upper'] = annotation['form'].upper()

class RemoveShortTokensRetagger(Retagger):
    """Removes tokens shorter than 5 characters, and removes attributes not listed in output_attributes."""
    def __init__(self, layer='tokens', attributes=('form',)):
        self.conf_param = []
        self.input_layers = [layer]
        self.output_layer = layer
        self.output_attributes = tuple(attributes)

    def _change_layer(self, text, layers, status):
        layer = layers[self.output_layer]
        redundant_attributes = [a for a in layer.attributes if a not in self.output_attributes]
        if redundant_attributes:
            layer.attributes = self.output_attributes
            for span in layer:
                for annotation in span.annotations:
                    for attr in redundant_attributes:
                        delattr(annotation, attr)
        to_delete = [span for span in layer if len(span.text) < 5]
        for span in to_delete:
            layer.remove_span(span)

class AddMissingTokensRetagger(Retagger):
    """Adds all missing whitespace-separated tokens into the layer."""
    def __init__(self, layer='tokens'):
        self.conf_param = []
        self.input_layers = [layer]
        self.output_layer = layer
        self.output_attributes = ('form',)

    def _change_layer(self, text, layers, status):
        layer = layers[self.output_layer]
        existing = {(span.start, span.end) for span in layer}
        for m in re.finditer(r'\S+', text.text):
            if (m.start(), m.end()) not in existing:
                layer.add_annotation((m.start(), m.end()), form=m.group(0))

class InconsistentRetagger(Retagger):
    """Declares an attribute it does not add."""
    def __init__(self, layer='tokens'):
        self.conf_param = []
        self.input_layers = [layer]
        self.output_layer = layer
        self.output_attributes = ('form', 'missing_attr')

    def _change_layer(self, text, layers, status):
        pass


class TestRetagLayer(unittest.TestCase):
    def setUp(self):
        self.schema = "test_retag_layer"
        self.storage = PostgresStorage(pgpass_file='~/.pgpass', schema=self.schema, dbname='test_db',
                                       create_schema_if_missing=True)

    def tearDown(self):
        delete_schema(self.storage)
        self.storage.close()

    def _make_collection(self, sparse=False, meta=None, create_index=False, ngram_index=None, tagger=None):
        collection = self.storage.add_collection(get_random_collection_name())
        with collection.insert() as collection_insert:
            for t in TEXTS:
                collection_insert(Text(t))
        tagger = tagger if tagger is not None else TokenTagger()
        if meta is not None:
            def row_mapper(row):
                status = {}
                layer = tagger.make_layer(text=row[1], status=status)
                return RowMapperRecord(layer=layer, meta=status)
            collection.create_layer(layer_template=tagger.get_layer_template(),
                                    data_iterator=collection.select(), row_mapper=row_mapper,
                                    meta=meta, sparse=sparse, create_index=create_index, ngram_index=ngram_index)
        else:
            collection.create_layer(tagger=tagger, sparse=sparse, create_index=create_index, ngram_index=ngram_index)
        return collection

    def _get_layers(self, collection, layer='tokens'):
        return {text_id: text[layer] for text_id, text in collection.select(layers=[layer])}

    def _table_rows(self, collection, layer='tokens'):
        return count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, layer))

    def _assert_no_retagging_leftovers(self, collection, layer='tokens'):
        self.assertFalse( retagged_layer_table_exists(self.storage, collection.name, layer) )
        self.assertEqual( collection.structure.load_retagging_structure(), {} )
        # Shadow structure table persists even after the retagging is completed
        self.assertTrue( retagged_structure_table_exists(self.storage, collection.name) )

    def _pkey_and_sequence(self, collection, layer='tokens'):
        regclass = Literal(layer_table_identifier(self.storage, collection.name, layer).as_string(self.storage.conn))
        with self.storage.conn.cursor() as cur:
            cur.execute(SQL("SELECT conname FROM pg_constraint WHERE conrelid = {}::regclass AND contype = 'p'").format(regclass))
            pkey = cur.fetchone()[0]
            cur.execute(SQL("SELECT s.relname FROM pg_class s JOIN pg_depend d ON d.objid = s.oid "
                            "WHERE d.refobjid = {}::regclass AND s.relkind = 'S'").format(regclass))
            seq = cur.fetchone()[0]
        self.storage.conn.commit()
        return pkey, seq

    def test_retag_layer_basic(self):
        collection = self._make_collection()
        old_layers = self._get_layers(collection)
        pkey_seq_before = self._pkey_and_sequence(collection)
        collection.retag_layer(UpperRetagger())
        self._assert_no_retagging_leftovers(collection)
        self.assertEqual(collection.structure['tokens']['attributes'], ('form', 'upper'))
        self.assertFalse(collection.structure['tokens']['sparse'])
        new_layers = self._get_layers(collection)
        self.assertEqual(new_layers.keys(), old_layers.keys())
        for text_id, layer in new_layers.items():
            self.assertEqual(layer.attributes, ('form', 'upper'))
            self.assertEqual(len(layer), len(old_layers[text_id]))
            for span in layer:
                self.assertEqual(span.annotations[0]['upper'], span.annotations[0]['form'].upper())
        # Table names, indexes, primary key and sequence names are preserved
        layer_table = layer_table_name(collection.name, 'tokens')
        self.assertTrue(table_exists(self.storage, layer_table))
        self.assertTrue(index_exists(self.storage, get_index_name_hash('%s__text_id' % layer_table)))
        self.assertEqual(self._pkey_and_sequence(collection), pkey_seq_before)
        self.assertEqual(self._table_rows(collection), len(TEXTS))
        # The retagged layer can be retagged again (also using a new instance of collection)
        collection2 = self.storage[collection.name]
        collection2.retag_layer(RemoveShortTokensRetagger())
        self.assertEqual(collection2.structure['tokens']['attributes'], ('form',))
        for text_id, layer in self._get_layers(collection2).items():
            self.assertTrue(all(len(span.text) >= 5 for span in layer))
        self.assertEqual(self._pkey_and_sequence(collection2), pkey_seq_before)
        # Old layer can still be extended in 'append' mode after retagging (id sequence works)
        with collection2.storage.conn.cursor() as cur:
            cur.execute(SQL('DELETE FROM {} WHERE text_id = 0').format(layer_table_identifier(self.storage, collection.name, 'tokens')))
        self.storage.conn.commit()
        collection2.create_layer(tagger=LongTokenTagger(), mode='append')
        self.assertEqual(self._table_rows(collection2), len(TEXTS))

    def test_retag_layer_non_sparse_to_sparse(self):
        collection = self._make_collection(sparse=False)
        collection.retag_layer(RemoveShortTokensRetagger(), sparse=True)
        self._assert_no_retagging_leftovers(collection)
        self.assertTrue(collection.is_sparse('tokens'))
        self.assertIsNotNone(collection.get_sparse_layer_template('tokens'))
        layers = self._get_layers(collection)
        # All texts are still retrieved (with empty layers)
        self.assertEqual(len(layers), len(TEXTS))
        non_empty = len([l for l in layers.values() if len(l) > 0])
        self.assertTrue(0 < non_empty < len(TEXTS))
        # Only non-empty layers are stored
        self.assertEqual(self._table_rows(collection), non_empty)

    def test_retag_layer_sparse_to_non_sparse(self):
        collection = self._make_collection(sparse=True, tagger=LongTokenTagger())
        stored_before = self._table_rows(collection)
        self.assertTrue(stored_before < len(TEXTS))
        # Retagger also annotates texts which had empty (unstored) layers
        collection.retag_layer(AddMissingTokensRetagger(), sparse=False)
        self._assert_no_retagging_leftovers(collection)
        self.assertFalse(collection.is_sparse('tokens'))
        self.assertEqual(self._table_rows(collection), len(TEXTS))
        for text_id, layer in self._get_layers(collection).items():
            self.assertEqual(len(layer), len(TEXTS[text_id].split()))

    def test_retag_layer_sparse_preserved(self):
        collection = self._make_collection(sparse=True, tagger=LongTokenTagger())
        collection.retag_layer(UpperRetagger())
        self.assertTrue(collection.is_sparse('tokens'))
        template = collection.get_sparse_layer_template('tokens', as_json=False)
        self.assertEqual(template.attributes, ('form', 'upper'))
        self.assertEqual(len(self._get_layers(collection)), len(TEXTS))

    def test_retag_layer_preserves_meta_and_index(self):
        collection = self._make_collection(meta={'token_count': 'int'}, create_index=True)
        meta_before = collection.get_layer_meta('tokens')
        collection.retag_layer(UpperRetagger())
        meta_after = collection.get_layer_meta('tokens')
        self.assertEqual(list(meta_after.columns), ['id', 'text_id', 'token_count'])
        self.assertEqual(sorted(meta_before['token_count'].tolist()), sorted(meta_after['token_count'].tolist()))
        layer_table = layer_table_name(collection.name, 'tokens')
        self.assertTrue(index_exists(self.storage, get_index_name_hash('%s_spans' % layer_table)))

    def test_retag_layer_deletes_ngram_index(self):
        collection = self._make_collection(ngram_index={'form': 2})
        self.assertTrue(collection.has_ngram_index('tokens'))
        collection.retag_layer(UpperRetagger())
        self.assertFalse(layer_ngrams_table_exists(self.storage, collection.name, 'tokens'))
        self.assertFalse(collection.has_ngram_index('tokens'))

    def test_retag_layer_blocks_with_auto_finish(self):
        collection = self._make_collection()
        retagger = UpperRetagger()
        collection.start_retagging(retagger, n_blocks=3)
        self.assertTrue(retagged_layer_table_exists(self.storage, collection.name, 'tokens'))
        retagging_struct = collection.structure.load_retagging_structure()['tokens']
        self.assertEqual(retagging_struct['attributes'], ('form', 'upper'))
        self.assertEqual(retagging_struct['n_blocks'], 3)
        self.assertEqual(retagging_struct['retagger'], 'UpperRetagger')
        # Old layer is unchanged during the retagging
        collection.retag_layer_block(retagger, (3, 2))
        collection.retag_layer_block(retagger, (3, 0))
        self.assertEqual(collection.structure['tokens']['attributes'], ('form',))
        self.assertEqual(sorted(collection.structure.load_retagging_structure()['tokens']['completed_blocks']), [0, 2])
        # Block already completed
        with self.assertRaises(PgCollectionException):
            collection.retag_layer_block(retagger, (3, 0))
        # Wrong number of blocks
        with self.assertRaises(ValueError):
            collection.retag_layer_block(retagger, (2, 1))
        # Last block: finishes automatically
        collection.retag_layer_block(retagger, (3, 1))
        self._assert_no_retagging_leftovers(collection)
        self.assertEqual(collection.structure['tokens']['attributes'], ('form', 'upper'))
        for text_id, layer in self._get_layers(collection).items():
            self.assertEqual(layer.attributes, ('form', 'upper'))
            self.assertEqual(len(layer), len(TEXTS[text_id].split()))

    def test_retag_layer_blocks_resume_and_manual_finish(self):
        collection = self._make_collection(sparse=True)
        failing_retagger = UpperRetagger(fail_on_text=TEXTS[6])
        collection.start_retagging(failing_retagger, sparse=True)   # n_blocks unspecified
        # Block (2, 0) has texts 0, 2, 4, 6 -- fails on text 4
        with self.assertRaises(Exception):
            collection.retag_layer_block(failing_retagger, (2, 0), query_length_limit=1)
        # Cannot start the same block again in 'new' mode
        with self.assertRaises(PgCollectionException):
            collection.retag_layer_block(UpperRetagger(), (2, 0))
        # Cannot finish: not all texts have been retagged
        with self.assertRaises(PgCollectionException):
            collection.finish_retagging('tokens')
        collection.retag_layer_block(UpperRetagger(), (2, 1), auto_finish=False)
        self.assertTrue(retagged_layer_table_exists(self.storage, collection.name, 'tokens'))
        # Continue the interrupted block (auto finish happens, because n_blocks was not specified
        # and all texts have been retagged)
        collection.retag_layer_block(UpperRetagger(), (2, 0), mode='append')
        self._assert_no_retagging_leftovers(collection)
        self.assertTrue(collection.is_sparse('tokens'))
        self.assertEqual(self._table_rows(collection), len([t for t in TEXTS if t]))
        for text_id, layer in self._get_layers(collection).items():
            self.assertEqual(layer.attributes, ('form', 'upper'))
            self.assertEqual(len(layer), len(TEXTS[text_id].split()))

    def test_retag_layer_modes(self):
        collection = self._make_collection()
        # Interrupted retagging
        with self.assertRaises(Exception):
            collection.retag_layer(UpperRetagger(fail_on_text=TEXTS[3]), query_length_limit=1)
        self.assertTrue(retagged_layer_table_exists(self.storage, collection.name, 'tokens'))
        self.assertEqual(collection.structure['tokens']['attributes'], ('form',))
        # 'new' mode fails: retagging in progress
        with self.assertRaises(PgCollectionException):
            collection.retag_layer(UpperRetagger())
        # Cannot change sparsity while continuing
        with self.assertRaises(ValueError):
            collection.retag_layer(UpperRetagger(), mode='append', sparse=True)
        # Cannot continue with a different retagger
        with self.assertRaises(PgCollectionException):
            collection.retag_layer(AddMissingTokensRetagger(), mode='append')
        # 'append' mode continues the retagging
        collection.retag_layer(UpperRetagger(), mode='append')
        self._assert_no_retagging_leftovers(collection)
        self.assertEqual(collection.structure['tokens']['attributes'], ('form', 'upper'))
        self.assertEqual(self._table_rows(collection), len(TEXTS))
        # 'append' mode fails if there is no retagging in progress
        with self.assertRaises(PgCollectionException):
            collection.retag_layer(UpperRetagger(), mode='append')
        # 'overwrite' discards the unfinished retagging
        collection.start_retagging(RemoveShortTokensRetagger(), layer_template=Layer('tokens', attributes=('form',)))
        collection.retag_layer(UpperRetagger(), mode='overwrite')
        self._assert_no_retagging_leftovers(collection)
        self.assertEqual(collection.structure['tokens']['attributes'], ('form', 'upper'))

    def test_abort_retagging(self):
        collection = self._make_collection()
        collection.start_retagging(UpperRetagger(), n_blocks=2)
        collection.retag_layer_block(UpperRetagger(), (2, 0))
        collection.abort_retagging('tokens')
        self._assert_no_retagging_leftovers(collection)
        self.assertEqual(collection.structure['tokens']['attributes'], ('form',))
        with self.assertRaises(PgCollectionException):
            collection.abort_retagging('tokens')
        with self.assertRaises(PgCollectionException):
            collection.finish_retagging('tokens')
        with self.assertRaises(PgCollectionException):
            collection.retag_layer_block(UpperRetagger(), (2, 1))

    def test_retagging_validation(self):
        collection = self._make_collection()
        # Not a retagger
        with self.assertRaises(TypeError):
            collection.retag_layer(TokenTagger())
        # Missing layer
        with self.assertRaises(PgCollectionException):
            collection.retag_layer(UpperRetagger(layer='missing'))
        # Declared output_attributes do not match the derived template
        with self.assertRaises(ValueError):
            collection.retag_layer(InconsistentRetagger())
        # Wrong layer template
        with self.assertRaises(ValueError):
            # fails before starting retagging
            collection.retag_layer(UpperRetagger(), layer_template=Layer('tokens', attributes=('form',)))
        with self.assertRaises(ValueError):
            # fails after starting retagging: expected layer template in database does not match with the 
            # output layer created by retagger
            collection.retag_layer(UpperRetagger(), layer_template=Layer('tokens', attributes=('form', 'upper'),
                                                                                   enveloping='something'))
        # Clean-up retagging table before the new try
        collection.abort_retagging('tokens')
        # Retagger produces layers that do not match the given template
        with self.assertRaises(ValueError):
            collection.retag_layer(InconsistentRetagger(),
                                   layer_template=Layer('tokens', attributes=('form', 'missing_attr')))
        collection.abort_retagging('tokens')
        self._assert_no_retagging_leftovers(collection)
        # Dependent layers
        collection.create_layer(tagger=EnvelopingTagger())
        with self.assertRaises(PgCollectionException):
            collection.retag_layer(UpperRetagger())
        with self.assertRaises(PgCollectionException):
            collection.start_retagging(UpperRetagger())
        # Already retagging
        collection.start_retagging(RemoveShortTokensRetagger(layer='chunks', attributes=()),
                                   layer_template=Layer('chunks', attributes=(), enveloping='tokens'))
        with self.assertRaises(PgCollectionException):
            collection.start_retagging(RemoveShortTokensRetagger(layer='chunks', attributes=()),
                                       layer_template=Layer('chunks', attributes=(), enveloping='tokens'))
        # Retagger name mismatch in block retagging
        with self.assertRaises(PgCollectionException):
            collection.retag_layer_block(AddMissingTokensRetagger(layer='chunks'), (1, 0))
        # Retagging an enveloping layer (without dependents) works
        collection.retag_layer_block(RemoveShortTokensRetagger(layer='chunks', attributes=()), (1, 0))
        self._assert_no_retagging_leftovers(collection, layer='chunks')
        self.assertEqual(collection.structure['chunks']['enveloping'], 'tokens')

    @staticmethod
    def _count_word_annotations(layer):
        return [(span.text, len(span.annotations)) for span in layer]

    def test_retagging_vabamorf_morph_analysis(self):
        # Test that retagging works with Vabamorf's tooling and pipeline
        from estnltk.taggers import VabamorfAnalyzer
        from estnltk.taggers import VabamorfDisambiguator
        from estnltk.taggers import PostMorphAnalysisTagger
        from estnltk.taggers import MorphAnalysisReorderer
        collection = self.storage.add_collection(get_random_collection_name())
        vm_analyzer      = VabamorfAnalyzer()
        vm_post_analyzer = PostMorphAnalysisTagger()
        vm_disambiguator = VabamorfDisambiguator()
        vm_reorderer     = MorphAnalysisReorderer()
        # Create collection with morphologically ambiguous words
        with collection.insert() as collection_insert:
            for t in ['Lae äpp kohe alla!', 'Naeris sädeles vees ja mees puhus mulle.']:
                collection_insert( Text(t).tag_layer( vm_analyzer.input_layers ) )
        collection.create_layer( tagger=vm_analyzer )
        morph_layers = list((self._get_layers(collection, layer=vm_analyzer.output_layer)).values())
        # Check count of ambiguous words before disambiguation
        self.assertListEqual( TestRetagLayer._count_word_annotations(morph_layers[0]), 
                              [('Lae', 7), ('äpp', 1), ('kohe', 2), ('alla', 2), ('!', 1)] )
        self.assertListEqual( TestRetagLayer._count_word_annotations(morph_layers[1]), 
                              [('Naeris', 7), ('sädeles', 1), ('vees', 1), ('ja', 1), ('mees', 2), 
                               ('puhus', 2), ('mulle', 3), ('.', 1)] )
        collection.retag_layer( vm_post_analyzer )
        collection.retag_layer( vm_disambiguator )
        collection.retag_layer( vm_reorderer )
        # Check count of ambiguous words after disambiguation
        morph_layers = list((self._get_layers(collection, layer=vm_disambiguator.output_layer)).values())
        self.assertListEqual( TestRetagLayer._count_word_annotations(morph_layers[0]), 
                              [('Lae', 2), ('äpp', 1), ('kohe', 1), ('alla', 1), ('!', 1)] )
        self.assertListEqual( TestRetagLayer._count_word_annotations(morph_layers[1]), 
                              [('Naeris', 1), ('sädeles', 1), ('vees', 1), ('ja', 1), ('mees', 1), 
                               ('puhus', 1), ('mulle', 1), ('.', 1)] )


if __name__ == '__main__':
    unittest.main()