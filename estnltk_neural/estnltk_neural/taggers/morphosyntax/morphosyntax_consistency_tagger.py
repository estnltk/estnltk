
from estnltk.taggers import Tagger
from estnltk import Layer
from estnltk.converters.serialisation_modules import syntax_v0
from estnltk.taggers.standard.syntax.syntax_dependency_retagger import SyntaxDependencyRetagger
import pandas as pd 
#from estnltk_neural.taggers import BasicConsistencyChecker, ElativeConstructionChecker, SyntaxMultierrorChecker
import estnltk_neural

class MorphoSyntaxConsistencyTagger(Tagger):
    """
    Tagger that combines multiple morphosyntax consistency error detection taggers.
    Creates a new layer with first tagger and then other taggers are used as retaggers.
    
    Returns morphosyntax layer with attributes:
    * {id} -- id form stanza layer;
    * {lemma} -- lemma from Vabamorf / "morph_analysis" layer;
    * {root_tokens} -- root_tokens from Vabamorf / "morph_analysis" layer;
    * {clitic} -- clitic from Vabamorf / "morph_analysis" layer;
    * {xpostag} -- partofspeech from Vabamorf / "morph_analysis" layer;
    * {feats} -- form from Vabamorf / "morph_analysis" layer;
    * {extended_feats} -- form from"morph_extended" layer;
    * {head} {deprel} -- form stanza layer;
    * {parent_span} {children} -- form stanza layer if "add_parent_and_children=True";
    * {error_type} -- type of error, for example: basic (morph and syntax inconsistency), syntax, elative construction or other
    * {match_type} -- specification of error_type, for example: None, linear_match, move_next, move_further, potential_match, rohkem, teel, ajamäärus, põhjusmäärus, viisimäärus
    * {paired} -- if error consists of an additional word, then its text and id
    * {correction} -- correction code or fix type 
    """

    conf_param = [ 'output_layer',  'input_layers', 'input_syntax_layer', 'elative_list_path', 'elative_dict', 'consistency_checker', 'elative_checker', 'multi_checker']
    output_attributes = ['id', 'lemma', 'root_tokens', 'clitic', 'xpostag', 'feats', 'extended_feats', 'head', 'deprel', 'error_type', 'match_type', 'paired', 'correction']
    input_layers = ()

    def __init__(self,
                elative_list_path:str=None,
                output_layer:str="morphosyntax_conflicts",
                input_syntax_layer:str='morphosyntax',
                elative_dict=None,
                input_layers=input_layers,
                consistency_checker=None,
                elative_checker=None,
                multi_checker=None,
                ):
        """Initialize MorphoSyntaxConsistencyTagger class.
        
        Parameters
        ----------
        elative_list_path: str 
            path to file with elative construction list
        output_layer: str (default: 'morphosyntax')
            Name of the layer where analysis results are stored.
        input_syntax_layer: str 
            Name of morphosyntax layer 
        elative_dict:
            elative constructions from file (elative_list_path) 
        input_layers: List[str] (default: ['words', 'sentences'])
            Names of the input words and sentences layers.
        consistency_checker:
            Tagger for basic consistency check; not provided by user
        elative_checker:
            Tagger for elative constructions check; not provided by user
        multi_checker:
            Tagger for checking other errors; not provided by user

        """

        self.output_layer = output_layer
        self.input_syntax_layer = input_syntax_layer
        self.input_layers=("words", self.input_syntax_layer,)

        elative_list = pd.read_csv(elative_list_path, sep=",")
        elative_dict = {}
        for i in range(len(elative_list)):
            pair = elative_list.iloc[i]
            if pair["member1"] in elative_dict.keys():
                elative_dict[pair["member1"]].append(pair["member2"])
            else:
                elative_dict[pair["member1"]] = [pair["member2"]]

        self.elative_dict = elative_dict


        self.consistency_checker = estnltk_neural.taggers.BasicConsistencyChecker(
                            morphosyntax_layer = self.input_syntax_layer,
                             output_layer=self.output_layer
                            )

        self.elative_checker = estnltk_neural.taggers.ElativeConstructionChecker(
                            morphosyntax_layer = self.input_syntax_layer,
                            elative_dict = self.elative_dict,
                            output_layer =self.output_layer,
                            use_retag=True
                            )

        self.multi_checker = estnltk_neural.taggers.SyntaxMultierrorChecker(
                            morphosyntax_layer = self.input_syntax_layer, 
                            use_retag=True,
                            output_layer=self.output_layer
                            )


    def _make_layer_template(self):
        layer = Layer(name=self.output_layer, text_object=None, 
                     attributes=self.output_attributes, parent=self.input_syntax_layer, 
                     ambiguous=True)
        #layer.layer.serialisation_module = syntax_v0.__version__
        return layer 

    
    def _make_layer(self, text, layers, status=None):

        layers2 = layers.copy()

        conflicts_layer = self.consistency_checker.make_layer( text, layers, status )
        layers2[self.output_layer] = conflicts_layer
        self.elative_checker.change_layer( text, layers2, status )
        self.multi_checker.change_layer( text, layers2, status )

        return conflicts_layer


