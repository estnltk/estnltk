
from estnltk.taggers import Tagger, Retagger
from estnltk import Layer
from collections import defaultdict
from estnltk.converters.serialisation_modules import syntax_v0


class SyntaxMultierrorChecker(Retagger):
    """
    Tags spans that are part of syntax or other errors.
    Currently covers cases like:
        - kellest/millest rohkem/vähem - if "rohkem/vähem" is not a child of the "kellest/millest" and instead a direct child of the verb then it is a syntax error 
        - teel kuhugi (obl in case: adit/all/ill) - if destination is not a child of "teel" then it is a syntax error 
        - sellest peale - if "peale" is a child of "sellest" then it is most likely an adverb of time
        - sellest hoolimata - if "hoolimata" is a child of "sellest" then it is most likely an adverbial of cause
        - vastavalt millele (all case) - if "vastavalt" is a child of "millele" then it is most likely an adverbial of manner
        - tänu millele - if "tänu" is a child of "millele" then it is most likely an adverbial of cause

    Returns/modifies morphosyntax_conflicts layer with attributes:
    * {id} -- id form stanza layer;
    * {lemma} -- lemma from Vabamorf / "morph_analysis" layer;
    * {root_tokens} -- root_tokens from Vabamorf / "morph_analysis" layer;
    * {clitic} -- clitic from Vabamorf / "morph_analysis" layer;
    * {xpostag} -- partofspeech from Vabamorf / "morph_analysis" layer;
    * {feats} -- form from Vabamorf / "morph_analysis" layer;
    * {extended_feats} -- form from"morph_extended" layer;
    * {head} {deprel} -- form stanza layer;
    * {parent_span} {children} -- form stanza layer if "add_parent_and_children=True";
    * {stanza_pos} {stanza_feats} {stanza_lemma} - from stanza layer; might be removed later on.
    * {error_type} -- type of error: syntax or other
    * {match_type} -- specification of error_type: rohkem, teel, ajamäärus, põhjusmäärus, viisimäärus
    * {paired} -- if error consists of an additional word, then its text and id
    * {correction} -- correction code or fix type 

    This tagger works either as a tagger (A) or as a retagger (B), depending on 
       whether the flag <code>use_retag</code> is disabled or enabled. As a Tagger, 
       it creates a new morphological conflicts layer, while as a Retagger, it adds to  
       an existing morphological conflicts layer. 
       
       A) If <code>use_retag</code> is False, then the tagger works as a tagger and 
       a new layer (<code>output_layer</code>) can be created by calling tagger's 
       tag(...) or make_layer(...) methods. 
       
       B) If <code>use_retag</code> is True, then <code>output_layer</code> must be set 
       to an existing morphological conflicts layer (which will become an input layer) and which then 
       can be expanded by calling tagger's retag(...) or change_layer(...) methods. 
    
    """

    conf_param = [ 'output_layer',  "morphosyntax_layer", "input_layers", "use_retag"]
    output_attributes = ['id', 'lemma', 'root_tokens', 'clitic', 'xpostag', 'feats', 'extended_feats', 'head', 'deprel', 'error_type', 'match_type', 'paired', 'correction']

    def __init__(self,
                morphosyntax_layer = None,
                output_layer:str="morphosyntax_conflicts",
                input_layers=[],
                use_retag:bool = False,

                ):
        """Initialize SyntaxMultierrorChecker class.
        
        Parameters
        ----------
        output_layer: str (default: 'morphosyntax')
            Name of the layer where analysis results are stored.
        input_layers: List[str] (default: ['words'])
            Names of the input words and sentences layers.
        morphosyntax_layer: str (default: None)
            Name of the existing morphosyntax layer where conflicts will be searched from.
        use_retag: bool (default False)
            if True then expands and existing conflicts layer 
            if False then creates new conflicts layer 
        """
        self.output_layer = output_layer
        self.input_layers=input_layers
        self.morphosyntax_layer = morphosyntax_layer
        self.use_retag = use_retag 

        if self.use_retag:  
            self.input_layers.append( self.output_layer ) # if tagger.retag() is used


    def _make_layer_template(self):
        
        layer = Layer(name=self.output_layer, text_object=None, 
                     attributes=self.output_attributes, parent=self.morphosyntax_layer, 
                     ambiguous=True)
        layer.layer.serialisation_module = syntax_v0.__version__
        return layer 

    
    def _make_layer(self, text, layers, status=None):

        layer = self._make_layer_template()
        layer.text_object = text

        stokens = text[self.morphosyntax_layer].spans 
        results = self._find_problems(stokens, 3)
        for res in results:
            annotations = res[2].annotations[0]
            annotation_dict = {}
            for elem in annotations.keys():
                if elem not in ["parent_span", "children"]:
                    annotation_dict[elem] = annotations[elem]
            annotation_dict["error_type"] = res[0].split("_")[0] if "_" in res[0] else "other"
            annotation_dict["match_type"] = res[0].split("_")[1] if "_" in res[0] else res[0]
            annotation_dict["paired"] = {"text:":res[1].text, "id": res[1]["id"], "parent_span":None, "children":None}
            annotation_dict["correction"] = None
            layer.add_annotation(res[2].base_span, annotation_dict)

        return layer


    def _change_layer(self, text, layers, status=None):

        assert self.output_layer in layers, f"Missing {self.output_layer} layer!"

        conflicts_layer = layers[self.output_layer]
        
        stokens = text[self.morphosyntax_layer].spans 
        results = self._find_problems(stokens, 3)
        for res in results:
            annotations = res[2].annotations[0]
            annotation_dict = {}
            for elem in annotations.keys():
                if elem not in ["parent_span", "children"]:
                    annotation_dict[elem] = annotations[elem]
            annotation_dict["error_type"] = res[0].split("_")[0] if "_" in res[0] else "other"
            annotation_dict["match_type"] = res[0].split("_")[1] if "_" in res[0] else res[0]
            annotation_dict["paired"] = {"text:":res[1].text, "id": res[1]["id"], "parent_span":None, "children":None}
            annotation_dict["correction"] = None
            conflicts_layer.add_annotation(res[2].base_span, annotation_dict)



    def _find_problems(self, words:list, window_space:int=3):
        # window_space determines how many words after/before have to be checked
        
        def get_window_words(words, limit_min, limit_max, current_idx, feats):
            # TODO: check sentence limits to not include "matches" from other senteces
            window_words = []
            c = current_idx-1
            while c >= limit_min:
                if any(f in words[c].feats for f in feats):
                    window_words.append(words[c])
                c -= 1
            c = current_idx+1
            while c <= limit_max:
                if any(f in words[c].feats for f in feats):
                    window_words.append(words[c])
                c += 1

            return window_words


        def get_window_limits(current_idx, wspace, len_words):
            limit_min = current_idx-wspace if current_idx-wspace >= 0 else 0
            limit_max = current_idx+wspace if current_idx+wspace<=len_words-1 else len_words-1
            return limit_min, limit_max 


        problems = []
        
        for i, word in enumerate(words):

            # TODO: check sentence limits to not include "matches" from other senteces

            # type: kellest/millest rohkem/vähem
            if word.text in ["rohkem", "vähem"]:  
                limit_min, limit_max = get_window_limits(i, window_space, len(words))
                window_words = get_window_words(words, limit_min, limit_max, i, ["el"])
                for prev in window_words:
                    if prev.head != word.id: # "millest" peaks olema rohkem/vähem alluv
                        problems.append(("syntax_rohkem", word, prev))


            # type: teel + adit/ill/all
            elif word.text.lower() in ["teel", "tagasiteel"]: 
                window_words = []
                limit_max = i+window_space if i+window_space<=len(words)-1 else len(words)-1
                c = i+1
                while c <= limit_max:
                    if any(f in words[c].feats for f in ["adit", "ill", "all"]) and words[c].deprel == 'obl':
                        window_words.append(words[c])
                    c += 1
                
                # järgnev sõna on sihtkoht
                for prev in window_words:
                    if prev.head != word.id or prev.head == word.head: # sihtkoht peab olema "teel" alluv
                        problems.append(( "syntax_teel", word, words[i+1]))


            # type: pisikesest peale        
            elif word.text in ["peale"]:  # pisikesest peale
                limit_min, limit_max = get_window_limits(i, window_space, len(words))
                limit_max = i
                window_words = get_window_words(words, limit_min, limit_max, i, ["el"])
                for prev in window_words:
                    if prev.id == word.head: # "pisikesest" alluv on "peale"
                        problems.append(("ajamäärus", word, prev))

            
            # type: kõigest hoolimata        
            elif word.text in ["hoolimata"]:  
                limit_min, limit_max = get_window_limits(i, window_space, len(words))
                limit_max = i
                window_words = get_window_words(words, limit_min, limit_max, i, ["el"])
                for prev in window_words:
                    if prev.id == word.head: # "kõigest" alluv on "hoolimata"
                        problems.append(("põhjusmäärus", word, prev))

            
            # type: vastavalt asendile
            elif word.text.lower() == "vastavalt": 
                limit_min, limit_max = get_window_limits(i, window_space, len(words))
                window_words = get_window_words(words, limit_min, limit_max, i, ["all"])
                for prev in window_words:
                    if prev.id == word.head: # vastavalt peab olema "asendile" alluv
                        problems.append(("viisimäärus", word, prev))


            # type: tänu sõjale        
            elif word.text.lower() == "tänu": 
                limit_min, limit_max = get_window_limits(i, window_space, len(words))
                limit_min = i
                window_words = get_window_words(words, limit_min, limit_max, i, ["all"])
                for prev in window_words:
                    if prev.id == word.head: # tänu peab olema "sõjale" alluv
                        problems.append(("põhjusmäärus", word, prev))
            

        return problems 




