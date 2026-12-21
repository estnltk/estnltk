import unittest
import pytest
import random

from estnltk import Text
from estnltk import get_logger_with_tqdm_handler
from estnltk.taggers import VabamorfTagger

from estnltk.storage.postgres import PostgresStorage, layer_table_identifier
from estnltk.storage.postgres import delete_schema, count_rows
from estnltk.storage.postgres import drop_layer_ngrams_table
from estnltk.storage.postgres import layer_ngrams_table_exists
from estnltk.storage.postgres import layer_ngrams_table_identifier
from estnltk.storage.postgres import PgCollectionException
from estnltk.storage.postgres.queries.layer_ngram_query import LayerNgramQuery
from estnltk.storage.postgres.queries.layer_query import LayerQuery


from estnltk.storage.postgres.tests.test_sparse_layer import ModuleRemainderNumberTagger

logger = get_logger_with_tqdm_handler('DEBUG')


def get_random_collection_name():
    return 'collection_{}'.format(random.randint(1, 1000000))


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
        collection.create_layer_index(layer2, index_type='ngram_index', ngram_index={"partofspeech": 3})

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


    def test_layer_ngram_index_creation_before_layer_creation(self):
        # Test that collection.add_layer() can be used to create layer ngram index 
        # before creating layer with collection.create_layer()
        collection_name = get_random_collection_name()
        collection = self.storage.add_collection(collection_name)

        with collection.insert() as collection_insert:
            text1 = Text("Tass tiksus mansardkorrusel.").tag_layer("sentences")
            collection_insert(text1, key=1)

            text2 = Text("Kuubik keelitas kaloreid.").tag_layer("sentences")
            collection_insert(text2, key=2)

        tagger = VabamorfTagger(disambiguate=False, output_layer='morph_analysis')
        # Create layer table and ngram index
        collection.add_layer(tagger.get_layer_template(), 
                             ngram_index={"lemma": 2}, 
                             create_ngram_index=True)
        # Fill layer table with data
        collection.create_layer(tagger=tagger, ngram_index={"lemma": 2}, mode='append')
        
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


    @pytest.mark.filterwarnings("ignore:Metadata items were lost during the sparse insertion")
    def test_layer_ngram_query_on_sparse_layer(self):
        # Test that LayerNgramQuery successfully works with sparse layers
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
