
filename = 'test.tlang'

variables = {}

def is_integer(word:str):
    numbers = ['0','1','2','3','4','5','6','7','8','9']
    for c in word:
        if not c in numbers:
            return False
    return True

def is_float(word:str):
    numbers = ['0','1','2','3','4','5','6','7','8','9',"."]
    for c in word:
        if not c in numbers:
            return False
    return True

def cleanWords(content:str):
    result = []
    cache = ""
    collectString = False
    for char in content:
        if char in ["'",'"']:
            collectString = True if not collectString else False
        if not collectString:
            if char in ['=','+','-','/','(',')',',']:
                if not cache == "":
                    result.append(cache)
                result.append(char)
                cache = "" # Clean Cache
                continue
            if char in [" ","\n",";"]:
                if cache == "":
                    continue
                if not collectString:
                    result.append(cache)
                    cache = ""
                    continue
        cache = cache + char
    return result

def call_func(name:str,params:list):
    print("Call: ",name)
    if name == "console.log":
        for param in params:
            print(param)

def tokenizer(words:list):
    result = []
    collect_variable = False
    for word in words:
        if word == "var":
            collect_variable = True
        elif word == "=":
            result.append("EQU")
        elif word == "+":
            result.append("PLUS")
        elif word == ",":
            pass
        elif is_integer(word):
            result.append("NUM:"+word)
        elif is_float(word):
            result.append('FLOAT:'+word)
        elif word.startswith('"'):
            result.append("STRING:"+word[1:len(word)-1])
        #elif word == "console.log":
        #    result.append("PRINT")
        elif word == "(":
            result.append("OPEN")
        elif word == ")":
            result.append("CLOSE")
        else:
            if collect_variable:
                result.append("VAR:"+word)
                collect_variable = False
            else:
                result.append("CALL:"+word)
    return result

def parser(tokenlist):
    global variables
    collectVariable = False
    currentVariable = ""
    is_print = False
    lastToken = ""
    func_params = []
    last_call = ""
    is_recv_params = False
    try:
        for token in tokenlist:
            if token.startswith("VAR:"):
                name = token[4:]
                variables[name] = 'undefound'
            if token == "EQU":
                if lastToken.startswith("VAR:"):
                    collectVariable = True
                    currentVariable = lastToken[4:]
                if lastToken.startswith("CALL:"):
                    collectVariable = True
                    currentVariable = lastToken[5:]
            elif token.startswith("STRING:"):
                if collectVariable:
                    variables[currentVariable] = token[7:]
                    collectVariable = False
                elif is_recv_params:
                    func_params.append(token[7:])
            elif token.startswith("CALL:"):
                if is_recv_params:
                    func_params.append(variables[token[5:]])
                else:
                    if collectVariable:
                        variables[currentVariable] = variables[token[5:]]
                    else:
                        last_call = token[5:]
            elif token.startswith("NUM:"):
                if collectVariable:
                    collectVariable = False
                    variables[currentVariable] = int(token[4:])
                elif is_recv_params:
                    func_params.append(int(token[4:]))
            elif token.startswith("FLOAT:"):
                if collectVariable:
                    collectVariable = False
                    variables[currentVariable] = float(token[6:])
                elif is_recv_params:
                    func_params.append(float(token[6:]))
            elif token == "PRINT":
                is_print = True
            elif token == "OPEN":
                is_recv_params = True
            elif token == "CLOSE":
                is_recv_params = False
                call_func(last_call,func_params)
                last_call = ""
                func_params = []
            lastToken = token
    except Exception as e:
        print(e)
    print("Variables: ",variables)
            

with open(filename,"r") as fp:
    words = cleanWords(fp.read())
    print("Words: ",words)
    tokens = tokenizer(words)
    print("Tokens: ",tokens)
    print("\n\n-------RUN--------")
    parser(tokens)