"""Test pgcollection's create_layer_ngram_index functionality: creating
ngram index for detached / fragmented layers that already contain data, 
and making layer ngram queries over the data.

Requires ~/.pgpass file with database connection settings to `test_db` database.
Schema/table creation and read/write rights are required.
"""
import random
import re
import unittest

from psycopg2.sql import SQL

from estnltk_core import Layer
from estnltk_core.taggers import Tagger
from estnltk_core.taggers import Retagger
from estnltk import Text
from estnltk import get_logger_with_tqdm_handler
from estnltk.storage.postgres import PgCollectionException
from estnltk.storage.postgres import PostgresStorage
from estnltk.storage.postgres import delete_schema
from estnltk.storage.postgres import count_rows
from estnltk.storage.postgres import layer_table_identifier
from estnltk.storage.postgres import layer_ngrams_table_name
from estnltk.storage.postgres import layer_ngrams_table_identifier
from estnltk.storage.postgres import layer_ngrams_table_exists
from estnltk.storage.postgres import drop_layer_ngrams_table
from estnltk.storage.postgres import get_index_name_hash
from estnltk.storage.postgres import index_exists

from estnltk.storage.postgres.queries.layer_ngram_query import LayerNgramQuery
from estnltk.storage.postgres.queries.layer_query import LayerQuery

from estnltk.storage.postgres.tests.test_sparse_layer import ModuleRemainderNumberTagger

logger = get_logger_with_tqdm_handler('DEBUG')

def get_random_collection_name():
    return 'collection_{}'.format(random.randint(1, 1000000))

# =============================================================
#    The old layer ngram index tests, originally in:           
#         tests/test_layer_ngram_query.py                      
# =============================================================

# Test creating a separate table for storing layer ngram index data
class TestLayerNgramIndexTable(unittest.TestCase):
    def setUp(self):
        schema = "test_schema"
        self.storage = PostgresStorage(pgpass_file='~/.pgpass', schema=schema, dbname='test_db', \
                                       create_schema_if_missing=True)

    def tearDown(self):
        delete_schema(self.storage)
        self.storage.close()

    def _test_simple_query_on_table( self, table_identifier ):
        from psycopg2.sql import SQL
        query = SQL('SELECT * FROM {}').format( table_identifier )
        rows = []
        with self.storage.conn.cursor() as cursor:
            try:
                cursor.execute( query )
            except:
                raise
            for row in cursor.fetchall():
                rows.append( row )
        return rows

    def test_create_layer_ngram_index_smoke(self):
        from estnltk.taggers import VabamorfTagger
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)
        
        with collection.insert() as collection_insert:
            text1 = Text("Tass tiksus mansardkorrusel tunnikese.").tag_layer("sentences")
            collection_insert(text1, key=1)

            text2 = Text("Kuubik keelitas kaloreid kimamast.").tag_layer("sentences")
            collection_insert(text2, key=2)

        tagger = VabamorfTagger(disambiguate=False, output_layer='morph_layer')

        # Create a layer without ngram index 
        collection.create_layer(tagger=tagger)

        # Sanity check : layer does not have any ngram index yet
        self.assertFalse( collection.has_ngram_index(tagger.output_layer) )

        # Create corresponding layer n-gram index (in a separate table)
        collection.create_layer_ngram_index( tagger.output_layer, \
                                             ngram_index={"lemma": 2, "partofspeech": 3} )
        
        # Sanity check : the ngram index table should now exist
        self.assertTrue( collection.has_ngram_index(tagger.output_layer) )
        
        # Validate that ngram_index in database matches the input ngram_index
        db_layer_ngram_index = collection.get_layer_ngram_index_dict(tagger.output_layer)
        self.assertEqual(db_layer_ngram_index, {"lemma": 2, "partofspeech": 3})
        
        # Validate that ngram index cannot be added twice (if overwrite=False)
        with self.assertRaises( PgCollectionException ):
            collection.create_layer_ngram_index( tagger.output_layer, \
                                                 ngram_index={"lemma": 2} )

        # Remove ngram index
        drop_layer_ngrams_table(self.storage, collection_name, tagger.output_layer)

        # Sanity check : the layer does not have ngram index anymore
        self.assertFalse( collection.has_ngram_index(tagger.output_layer) )
        
        # Validate that ngram index cannot be added with wrong attribute names 
        with self.assertRaises( PgCollectionException ):
            collection.create_layer_ngram_index( tagger.output_layer, \
                                                 ngram_index={"random_attribute": 2} )

        # Create layer ngram index index
        collection.create_layer_ngram_index( tagger.output_layer, \
                                             ngram_index={"root": 2, "form": 2} )

        # Sanity check : the ngram index should now exist
        self.assertTrue( collection.has_ngram_index(tagger.output_layer) )

        # Validate that ngram_index in database matches the input ngram_index
        db_layer_ngram_index = collection.get_layer_ngram_index_dict(tagger.output_layer)
        self.assertEqual(db_layer_ngram_index, {"root": 2, "form": 2})

        # Try to remove whole layer : we get an exception because layer 
        # ngram table also exists
        with self.assertRaises( PgCollectionException ):
            collection.delete_layer(tagger.output_layer, cascade=False)
        
        self.assertTrue( collection.has_ngram_index(tagger.output_layer) )
        
        # But deletion works if cascade=True
        collection.delete_layer(tagger.output_layer, cascade=True)

        # Sanity check : the layer does not have ngram index anymore
        self.assertFalse( layer_ngrams_table_exists(self.storage, collection_name, tagger.output_layer) )

        # Clean-up
        self.storage.delete_collection(collection.name)

    @staticmethod
    def _sort_ngrams_columns_in_list( ngrams_query_result ):
        lists_with_sorted_columns = []
        for ngrams_row in ngrams_query_result:
            sorted_ngrams_row = []
            for item in ngrams_row:
                if isinstance( item, list ):
                    sorted_ngrams_row.append( sorted(item) )
                else:
                    sorted_ngrams_row.append( item )
            lists_with_sorted_columns.append( tuple(sorted_ngrams_row) )
        return lists_with_sorted_columns

    def test_create_and_fill_layer_ngram_table(self):
        from estnltk.taggers import VabamorfTagger
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)
        
        with collection.insert() as collection_insert:
            text1 = Text("Tass tiksus mansardkorrusel.").tag_layer("sentences")
            collection_insert(text1, key=1)

            text2 = Text("Kuubik keelitas kaloreid.").tag_layer("sentences")
            collection_insert(text2, key=2)

        tagger = VabamorfTagger(disambiguate=False, output_layer='morph_layer')

        # Sanity check : the table does not exist yet
        self.assertFalse( layer_ngrams_table_exists(self.storage, collection_name, tagger.output_layer) )
        
        # Create layer table 
        collection.create_layer( tagger=tagger )
        # Create corresponding layer n-gram index, in a separate table 
        collection.create_layer_ngram_index( tagger.output_layer, ngram_index={"lemma": 2, "partofspeech": 3} )

        # Sanity check : the table has been created
        self.assertTrue( layer_ngrams_table_exists(self.storage, collection_name, tagger.output_layer) )

        # Validate contents of the n-grams table
        ngrams_table_content = \
            self._test_simple_query_on_table( \
                 layer_ngrams_table_identifier(self.storage, collection.name, tagger.output_layer) )
        expected_result = \
            [(1, 1, ['tiksuma', 'Tass', 'tiks', 'tass', 'mansardkorrus', '.', 'tiks-mansardkorrus', 
                     'Tass-tiks', 'tiksuma-mansardkorrus', 'mansardkorrus-.', 'Tass-tiksuma', 'tass-tiks', 
                     'tass-tiksuma'], 
                    ['S', 'H', 'Z', 'V', 'S-S', 'S-V', 'V-S', 'S-Z', 'H-S', 'H-V', 'H-S-S', 'V-S-Z', 'S-V-S', 
                     'S-S-S', 'S-S-Z', 'H-V-S']), 
             (2, 2, ['kuubik', 'keelitama', 'kalor', '.', 'Kuubik', 'Kuubik-keelitama', 'kalor-.', 
                     'kuubik-keelitama', 'keelitama-kalor'], ['S', 'H', 'Z', 'V', 'V-S', 'S-V', 'S-Z', 'H-V', 
                     'H-V-S', 'V-S-Z', 'S-V-S'])]
        self.assertListEqual( TestLayerNgramIndexTable._sort_ngrams_columns_in_list( ngrams_table_content ), \
                              TestLayerNgramIndexTable._sort_ngrams_columns_in_list( expected_result ) )

        # Clean-up
        self.storage.delete_collection(collection.name)


# Test making layer ngram queries
class TestLayerNgramQuery(unittest.TestCase):
    def setUp(self):
        schema = "test_schema"
        self.storage = PostgresStorage(pgpass_file='~/.pgpass', schema=schema, dbname='test_db', \
                                       create_schema_if_missing=True)

    def tearDown(self):
        delete_schema(self.storage)
        self.storage.close()

    def test_layer_ngram_query(self):
        # Test making layer ngram queries (basic functionality)
        from estnltk.taggers import VabamorfTagger
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)

        id1 = 1
        id2 = 2

        with collection.insert() as collection_insert:
            text1 = Text("Ööbik laulab puu otsas.").tag_layer(["sentences"])
            collection_insert(text1, key=id1)

            text2 = Text("Mis kell on?").tag_layer(["sentences"])
            collection_insert(text2, key=id2)

        layer1 = "layer1"
        layer2 = "layer2"
        tagger1 = VabamorfTagger(disambiguate=False, output_layer=layer1)
        tagger2 = VabamorfTagger(disambiguate=False, output_layer=layer2)

        # Create layers
        collection.create_layer(tagger=tagger1)
        collection.create_layer(tagger=tagger2)

        # Create corresponding layer n-gram indexes, in a separate table 
        collection.create_layer_ngram_index( tagger1.output_layer, ngram_index={"lemma": 2} )
        collection.create_layer_ngram_index( tagger2.output_layer, ngram_index={"partofspeech": 3} )

        # Add indexes to layers
        collection.create_layer_index(layer1, index_type='ngram_index', ngram_index={"lemma": 2})
        collection.create_layer_index(layer2, index_type='ngram_index') # ngram_index will be retrieved automatically

        self.assertEqual(
            count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, layer1)), 2)
        self.assertEqual(
            count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, layer2)), 2)

        res = list(collection.select(query=LayerNgramQuery({
            layer1: {"lemma": [("otsas", ".")]}})))
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], id1)

        res = list(collection.select(query=LayerNgramQuery({
            layer1: {"lemma": [("mis", "kell")]}})))
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], id2)

        res = list(collection.select(query=LayerNgramQuery({
            layer1: {"lemma": [("mis",)]}})))
        self.assertEqual(len(res), 1)

        res = list(collection.select(query=LayerNgramQuery({
            layer1: {
                "lemma": [[("mis", "kell")],  # "mis-kell" OR "otsas-."
                          [("otsas", ".")]]
            }})))
        self.assertEqual(len(res), 2)

        res = list(collection.select(query=LayerNgramQuery({
            layer1: {
                "lemma": [[("mis", "kell"),  # "mis-kell" AND "otsas-."
                           ("otsas", ".")]]
            }})))
        self.assertEqual(len(res), 0)

        # "Ööbik laulab puu otsas." ->[['H', 'S'], ['V'], ['S', 'S'], ['D', 'K', 'V', 'S'], ['Z']]
        # "Mis kell on?" -> [['P', 'P'], ['S'], ['V', 'V'], ['Z']]
        res = list(collection.select(query=LayerNgramQuery({
            layer2: {"partofspeech": [("S", "V", "S")]}})))  # Ööbik laulab puu
        self.assertEqual(len(res), 1)

        res = list(collection.select(query=LayerNgramQuery({
            layer2: {"partofspeech": [("S", "V")]}})))  # 2-grams are also indexed
        self.assertEqual(len(res), 2)

        res = list(collection.select(query=LayerNgramQuery({
            layer2: {"partofspeech": [[("S", "V", "S")],  # "Ööbik laulab puu" OR "Mis kell on"
                                      [("P", "S", "V")]]}})))
        self.assertEqual(len(res), 2)

        res = list(collection.select(query=LayerNgramQuery({
            layer2: {"partofspeech": [[("S", "V", "S"), ("S", "D", "Z")]]}})))  # "Ööbik laulab puu" AND "puu otsas ."
        self.assertEqual(len(res), 1)

        res = list(collection.select(query=LayerNgramQuery({
            layer1: {"lemma": [("puu", "otsas")]},
            layer2: {"partofspeech": [("S", "V", "S")]},  # "laulma-puu-otsas"
        })))
        self.assertEqual(len(res), 1)

        self.storage.delete_collection(collection.name)

    def test_layer_ngram_query_on_layer_wo_ngram_index(self):
        # Test an invalid query: LayerNgramQuery on a layer that does not have ngram_index columns
        from estnltk.taggers import VabamorfTagger
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)
        
        with collection.insert() as collection_insert:
            text1 = Text("Kass tiksus mansardkorrusel.").tag_layer(["sentences"])
            collection_insert(text1)
            text2 = Text("Kas kuubik kerib pinget ?").tag_layer(["sentences"])
            collection_insert(text2)
        
        collection.create_layer( tagger=VabamorfTagger(disambiguate=False) )
        
        # Attempt to make LayerNgramQuery on a layer that misses ngram_index
        # This should rise an Exception
        with self.assertRaises( Exception ):
            res = list( collection.select( query = LayerNgramQuery( {'morph_analysis': {"lemma": [("kass",)]}} ) ) )
        
        self.storage.delete_collection(collection.name)

    def test_layer_ngram_query_in_combination_with_layer_query(self):
        # Test combinations of LayerNgramQuery and LayerQuery
        from estnltk.taggers import VabamorfTagger
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)

        with collection.insert() as collection_insert:
            text1 = Text("Kass tiksus mansardkorrusel.").tag_layer(["morph_analysis"])
            text1.meta['insert_id'] = 1
            collection_insert(text1)

            text2 = Text("Kas kuubik kerib pinget ?").tag_layer(["morph_analysis"])
            text2.meta['insert_id'] = 2
            collection_insert(text2)
            
            text3 = Text("Koomik paarutab perimeetril.").tag_layer(["morph_analysis"])
            text3.meta['insert_id'] = 3
            collection_insert(text3)

        layer_w_lemma_ngrams   = "layer1"
        layer_pos_lemma_ngrams = "layer2"

        tagger1 = VabamorfTagger(disambiguate=False, output_layer=layer_w_lemma_ngrams)
        tagger2 = VabamorfTagger(disambiguate=False, output_layer=layer_pos_lemma_ngrams)

        # Create layers
        collection.create_layer(tagger=tagger1)
        collection.create_layer(tagger=tagger2)

        # Create corresponding layer n-gram indexes
        collection.create_layer_ngram_index( tagger1.output_layer, ngram_index={"lemma": 2} )
        collection.create_layer_ngram_index( tagger2.output_layer, ngram_index={"partofspeech": 3} )

        # Add indexes to layers
        collection.create_layer_index(layer_w_lemma_ngrams, index_type='ngram_index', ngram_index={"lemma": 2})
        collection.create_layer_index(layer_pos_lemma_ngrams, index_type='ngram_index', ngram_index={"partofspeech": 3})

        self.assertEqual(
            count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, layer_w_lemma_ngrams)), 3)
        self.assertEqual(
            count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, layer_pos_lemma_ngrams)), 3)
        
        # Q1 : lemma='mansardkorrus' AND lemma=("kass", "tiksuma")
        res = list(collection.select( query = LayerQuery(layer_name="morph_analysis", lemma='mansardkorrus') & \
                                              LayerNgramQuery( {layer_w_lemma_ngrams: {"lemma": [("kass", "tiksuma")]}} )  ) )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][1].meta['insert_id'], 1)

        # Q2 : lemma='pinge' OR lemma=("paarutama", "perimeeter")
        res = list(collection.select( query = LayerQuery(layer_name="morph_analysis", lemma='pinge') | \
                                              LayerNgramQuery( {layer_w_lemma_ngrams: {"lemma": [("paarutama", "perimeeter")]}} )  ) )
        self.assertEqual(len(res), 2)
        self.assertSetEqual( { text.meta['insert_id'] for id, text in res }, {2, 3} )

        # Q3 : lemma='.' AND partofspeech=("S", "V")
        res = list(collection.select( query = LayerQuery(layer_name=layer_w_lemma_ngrams, lemma='.') & \
                                              LayerNgramQuery( {layer_pos_lemma_ngrams: {"partofspeech": [("S", "V")]}} )  ) )
        self.assertEqual(len(res), 2)
        self.assertSetEqual( { text.meta['insert_id'] for id, text in res }, {1, 3} )
        
        # Q4 : lemma='.' AND partofspeech=("S", "V")
        res = list(collection.select( query = LayerQuery(layer_name=layer_w_lemma_ngrams, lemma='.') | \
                                              LayerNgramQuery( {layer_pos_lemma_ngrams: {"partofspeech": [("D", "S")]}} )  ) )
        self.assertEqual(len(res), 3)
        self.assertSetEqual( { text.meta['insert_id'] for id, text in res }, {1, 2, 3} )
        
        # Q5 : lemma='pinge' AND lemma='kas' AND partofspeech=("S", "V")
        res = list(collection.select( query = LayerQuery(layer_name="morph_analysis", lemma='pinge') & \
                                              LayerQuery(layer_name=layer_w_lemma_ngrams, lemma='kas') & \
                                              LayerNgramQuery( {layer_pos_lemma_ngrams: {"partofspeech": [("D", "S")]}} )  ) )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][1].meta['insert_id'], 2)
        
        self.storage.delete_collection(collection.name)

    def test_layer_creation_with_layer_ngram_index_creation(self):
        # Test that collection.create_layer() can be used to create both 
        # layer and layer ngram index. However, the layer will be created 
        # first and only afterwards the layer ngram index will be added
        from estnltk.taggers import VabamorfTagger
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)

        with collection.insert() as collection_insert:
            text1 = Text("Tass tiksus mansardkorrusel.").tag_layer("sentences")
            collection_insert(text1, key=1)

            text2 = Text("Kuubik keelitas kaloreid.").tag_layer("sentences")
            collection_insert(text2, key=2)

        tagger = VabamorfTagger(disambiguate=False, output_layer='morph_analysis')
        # Create layer table
        with self.assertWarnsRegex(UserWarning, \
                  r'\(!\) Creating layer ngram index tables via add_layer\(\.\.\.\) method is deprecated' ):
            # add_layer gives warning because adding ngram_index has no effect
            collection.add_layer(tagger.get_layer_template(), 
                                 ngram_index={"lemma": 2}, 
                                 create_ngram_index=True)
        # Sanity check : the ngram index is still missing
        self.assertFalse( collection.has_ngram_index(tagger.output_layer) )
        
        # Fill layer table with data (and add layer ngram index)
        collection.create_layer(tagger=tagger, ngram_index={"lemma": 2}, mode='append')
        
        # Sanity check : the ngram index has been created
        self.assertTrue( collection.has_ngram_index(tagger.output_layer) )
        
        # Test queries
        # Q1 : lemma=("keelitama", "kalor")
        res = list(collection.select( query = LayerNgramQuery( {'morph_analysis': {"lemma": [("keelitama", "kalor")]}} ) ) )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], 2)

        # Q2 : lemma='mansardkorrus' AND lemma=("kass", "tiksuma")
        res = list(collection.select( query = LayerQuery(layer_name="morph_analysis", lemma='mansardkorrus') & \
                                              LayerNgramQuery( {'morph_analysis': {"lemma": [("tass", "tiksuma")]}} )  ) )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], 1)

    def test_layer_ngram_query_on_sparse_layer(self):
        # Test that LayerNgramQuery successfully works with sparse layers
        import warnings
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)
        # Assert structure version 3.0+ (required for sparse layers)
        self.assertGreaterEqual(collection.version , '3.0')
        
        # Add regular (non-sparse) layers
        with collection.insert() as collection_insert:
            for i in range(30):
                text = Text('Selle teksti number: {}, ülejärgmise number: {}'.format(i, i+2))
                text.tag_layer('words')
                text.meta['number'] = i
                collection_insert( text )
        
        # Add sparse layers with n-gram indexes
        even_number_tagger = ModuleRemainderNumberTagger('even_numbers', 2, 0, 
                                                         force_str_values=True)
        sixth_number_tagger = ModuleRemainderNumberTagger('sixth_numbers', 6, 0, 
                                                          parent_layer='even_numbers',
                                                          force_str_values=True)

        # Create layers
        with warnings.catch_warnings():
            # Ignore warnings about lost metadata items
            warnings.filterwarnings("ignore", message='Metadata items were lost during the sparse insertion')
            collection.create_layer( tagger=even_number_tagger, sparse=True )
            collection.create_layer( tagger=sixth_number_tagger, sparse=True )

        # Create corresponding layer n-gram indexes
        collection.create_layer_ngram_index( even_number_tagger.output_layer, ngram_index={'normalized': 2} )
        collection.create_layer_ngram_index( sixth_number_tagger.output_layer, ngram_index={'normalized': 2} )

        # Add indexes to layers
        collection.create_layer_index('even_numbers', index_type='ngram_index', ngram_index={'normalized': 2})
        collection.create_layer_index('sixth_numbers', index_type='ngram_index', ngram_index={'normalized': 2})

        # Make initial assertion about rows
        self.assertEqual(
            count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, 'even_numbers')), 15)
        self.assertEqual(
            count_rows(self.storage, table_identifier=layer_table_identifier(self.storage, collection.name, 'sixth_numbers')), 10)
        
        # Q1 : 'normalized': [("2", "4")]
        res = list(collection.select( query = LayerNgramQuery( {'even_numbers': {'normalized': [("2", "4")]}} ) ) )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0][0], 2)
        self.assertEqual(res[0][1].text, 'Selle teksti number: 2, ülejärgmise number: 4')

        # Q2 : 'normalized': [("8", "10")] | 'normalized': [("16", "18")]
        res = list(collection.select( query = LayerNgramQuery( {'even_numbers': {'normalized': [("8", "10")]}} ) | 
                                              LayerNgramQuery( {'even_numbers': {'normalized': [("16", "18")]}} ),
                                      layers=['even_numbers']) )
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0][1].text, 'Selle teksti number: 8, ülejärgmise number: 10')
        self.assertEqual(res[1][1].text, 'Selle teksti number: 16, ülejärgmise number: 18')
        self.assertTrue('even_numbers' in res[0][1].layers)
        self.assertTrue('even_numbers' in res[1][1].layers)
        self.assertEqual( len(res[0][1]['even_numbers']), 2 )
        self.assertEqual( len(res[1][1]['even_numbers']), 2 )
        
        # Q3 : 'normalized': [("14", "16")] | 'normalized': [("18", "20")]
        res = list(collection.select( query = LayerNgramQuery( {'even_numbers': {'normalized': [("14", "16")]}} ) | 
                                              LayerNgramQuery( {'even_numbers': {'normalized': [("18", "20")]}} ),
                                      layers=['sixth_numbers']) )
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0][1].text, 'Selle teksti number: 14, ülejärgmise number: 16')
        self.assertEqual(res[1][1].text, 'Selle teksti number: 18, ülejärgmise number: 20')
        self.assertTrue('even_numbers' in res[0][1].layers)
        self.assertTrue('even_numbers' in res[1][1].layers)
        self.assertTrue('sixth_numbers' in res[0][1].layers)
        self.assertTrue('sixth_numbers' in res[1][1].layers)
        self.assertEqual( len(res[0][1]['sixth_numbers']), 0 )
        self.assertEqual( len(res[1][1]['sixth_numbers']), 1 )

        # Q4 : LayerNgramQuery: 'normalized': [("8", "10")] | 'normalized': [("22", "24")] | 
        #      LayerQuery:       sixth_numbers.normalized=12 | sixth_numbers.normalized=18
        res = list(collection.select( query = LayerNgramQuery( {'even_numbers': {'normalized': [("8", "10")]}} ) | 
                                              LayerNgramQuery( {'even_numbers': {'normalized': [("22", "24")]}} ) |
                                              LayerQuery(layer_name='sixth_numbers', normalized='12') |
                                              LayerQuery(layer_name='sixth_numbers', normalized='18'),
                                      layers=['sixth_numbers']) )
        self.assertEqual(len(res), 6)
        self.assertEqual(res[0][1].text, 'Selle teksti number: 8, ülejärgmise number: 10')  # LayerNgramQuery
        self.assertEqual(res[1][1].text, 'Selle teksti number: 10, ülejärgmise number: 12') # LayerQuery
        self.assertEqual(res[2][1].text, 'Selle teksti number: 12, ülejärgmise number: 14') # LayerQuery
        self.assertEqual(res[3][1].text, 'Selle teksti number: 16, ülejärgmise number: 18') # LayerQuery
        self.assertEqual(res[4][1].text, 'Selle teksti number: 18, ülejärgmise number: 20') # LayerQuery
        self.assertEqual(res[5][1].text, 'Selle teksti number: 22, ülejärgmise number: 24') # LayerNgramQuery
        self.assertEqual( len(res[0][1]['sixth_numbers']), 0 )
        self.assertEqual( len(res[1][1]['sixth_numbers']), 1 )
        self.assertEqual( len(res[2][1]['sixth_numbers']), 1 )
        self.assertEqual( len(res[3][1]['sixth_numbers']), 1 )
        self.assertEqual( len(res[4][1]['sixth_numbers']), 1 )
        self.assertEqual( len(res[5][1]['sixth_numbers']), 1 )
        
        self.storage.delete_collection(collection.name)


# =====================================================
#    The following code has been (mostly) generated    
#      by Claude Opus 5.5 (2026-12-18)                 
# =====================================================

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
        # Validate that ngram_index in database matches the input ngram_index
        db_layer_ngram_index = collection.get_layer_ngram_index_dict('tokens')
        self.assertEqual(db_layer_ngram_index, {'lower': 2, 'form': 1})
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
        # Validate that ngram_index in database matches the input ngram_index
        db_layer_ngram_index = collection.get_layer_ngram_index_dict('tokens')
        self.assertEqual(db_layer_ngram_index, {'lower': 2})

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
