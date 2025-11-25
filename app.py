import os
import io
import sys
import subprocess # Added for checking Stockfish availability early
from flask import Flask, render_template, request
import chess
import chess.pgn
import chess.engine
from typing import Dict, Any, List, Tuple

# === CONFIG CLASS ===
class Config:
    """Centralized configuration for the application."""
    # 1. PATH RESOLUTION: Rely primarily on ENV var or a predictable local path.
    STOCKFISH_PATH = os.environ.get(
        "STOCKFISH_PATH", 
        os.path.join(os.getcwd(), r'stockfish\stockfish.exe')
    )
    
    # Analysis parameters
    ANALYSIS_DEPTH = int(os.environ.get("ANALYSIS_DEPTH", 12))
    ENGINE_TIMEOUT = float(os.environ.get("ENGINE_TIMEOUT", 0.2))

    # Loss thresholds (centipawns)
    THRESHOLDS = {
        "Blunder": 300,   # >= 300 cp loss
        "Mistake": 100,   # 100 - 299 cp loss
        "Inaccuracy": 30, # 30 - 99 cp loss
        "Good": 10        # 10 - 29 cp loss
    }

    # Accuracy scoring - used to calculate overall game accuracy percentage
    ACCURACY_POINTS = {
        "Excellent": 1.00,
        "Good": 0.90,
        "Inaccuracy": 0.60,
        "Mistake": 0.30,
        "Blunder": 0.00
    }

# --- END CONFIG ---

# Initialize Flask app
app = Flask(__name__, static_folder="static", template_folder="templates")


def check_stockfish_available(path: str) -> bool:
    """Checks if the Stockfish executable exists and runs."""
    if not os.path.exists(path) or not os.path.isfile(path):
        return False
    
    try:
        # Try to execute it and check for the UCI header
        # Timeout is low since we just need to see the header
        result = subprocess.run(
            [path], 
            input=b"uci\nisready\nquit\n", 
            capture_output=True, 
            timeout=5, 
            check=True
        )
        return b"Stockfish" in result.stdout
    except (FileNotFoundError, PermissionError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False

# Pre-check Stockfish availability on startup
if not check_stockfish_available(Config.STOCKFISH_PATH):
    print(f"❌ CRITICAL ERROR: Stockfish executable not found or not functional at: {Config.STOCKFISH_PATH}", file=sys.stderr)
    print("\nDEPLOYMENT INSTRUCTIONS:", file=sys.stderr)
    print("1. Ensure the Stockfish executable is correctly placed (e.g., in a 'stockfish' folder).", file=sys.stderr)
    print("2. Make sure the executable has permissions (chmod +x stockfish).", file=sys.stderr)
    print("3. For cloud deployment (like Docker), set the STOCKFISH_PATH environment variable.", file=sys.stderr)
    # Don't sys.exit here, let the web app start and display the error in the UI
    # but store the fact that it failed.
    STOCKFISH_INITIALIZED = False
else:
    STOCKFISH_INITIALIZED = True
    print(f"✅ Stockfish found and initialized at: {Config.STOCKFISH_PATH}")


def categorize_loss(cp_loss: int) -> str:
    """Categorizes the centipawn loss based on the predefined thresholds."""
    if cp_loss >= Config.THRESHOLDS["Blunder"]:
        return "Blunder"
    elif cp_loss >= Config.THRESHOLDS["Mistake"]:
        return "Mistake"
    elif cp_loss >= Config.THRESHOLDS["Inaccuracy"]:
        return "Inaccuracy"
    elif cp_loss >= Config.THRESHOLDS["Good"]:
        return "Good"
    # Loss < 10 centipawns is considered Excellent
    else:
        return "Excellent"


def analyze_moves_from_game(game: chess.pgn.Game) -> Tuple[List[Dict[str, Any]], float, float]:
    """
    Analyzes all moves in a chess.pgn.Game object using Stockfish.
    Calculates CP loss per move and overall player accuracy.
    """
    if not STOCKFISH_INITIALIZED:
        raise FileNotFoundError("Stockfish engine failed to initialize during startup.")
    
    results = []
    board = game.board()

    try:
        # Use 'with' statement for robust engine management
        with chess.engine.SimpleEngine.popen_uci(Config.STOCKFISH_PATH) as engine:
            
            # Set a common starting evaluation limit
            limit = chess.engine.Limit(depth=Config.ANALYSIS_DEPTH)

            # Renamed for clarity: ply_number is the half-move count
            ply_number = 0 
            node = game
            white_points = black_points = 0.0
            white_moves = black_moves = 0

            while node.variations:
                
                is_white_move = board.turn == chess.WHITE
                
                # 2. Analyze the current position (BEFORE the move) for the best score
                info_multi = engine.analyse(board, limit, multipv=1)
                
                # Get the best score possible, from the perspective of the side TO MOVE
                best_score_pov_obj = info_multi[0]["score"].pov(board.turn)
                
                # Calculate CP loss threshold: 100000 is for simplicity, 
                # but better to use a value that doesn't exceed 100000 too much, e.g. 50000.
                mate_value = 50000 
                best_score_pov = best_score_pov_obj.score(mate_score=mate_value) or 0
                
                # 1. Get the move the player actually played
                next_node = node.variation(0)
                move = next_node.move
                san = board.san(move)
                
                # 3. Apply the actual move played
                board.push(move)

                # 4. Eval AFTER move to get the score of the position reached
                info_after = engine.analyse(board, limit)
                # The score is from the perspective of the side that just moved (opposite of board.turn)
                score_after_pov_obj = info_after["score"].pov(not board.turn)
                score_after_pov = score_after_pov_obj.score(mate_score=mate_value) or 0
                
                # 5. Calculate the Centipawn Loss (CP Loss)
                
                # **REFINEMENT: Explicit Mate Loss Check**
                cp_loss = 0
                if best_score_pov_obj.is_mate() and not score_after_pov_obj.is_mate():
                    # Missed a forced mate! Absolute Blunder.
                    cp_loss = Config.THRESHOLDS["Blunder"] * 2 # Set to an undeniable blunder value
                elif best_score_pov_obj.is_mate() and score_after_pov_obj.is_mate():
                    # Played a mate, but maybe not the quickest one.
                    # Base loss on the difference in mate length (e.g., 100 cp per move difference)
                    mate_diff = score_after_pov_obj.mate() - best_score_pov_obj.mate()
                    cp_loss = max(0, mate_diff * 100) 
                else:
                    # Standard Centipawn loss calculation
                    cp_loss = max(0, best_score_pov - score_after_pov)

                # The score *to display* is the position evaluation from White's perspective
                actual_score_cp = info_after["score"].white().score(mate_score=mate_value) or 0
                
                category = categorize_loss(cp_loss)

                # Append results
                results.append({
                    "move_number": (ply_number // 2) + 1,
                    "turn": "White" if is_white_move else "Black",
                    "move_san": san,
                    "actual_score_cp": actual_score_cp,
                    "cp_loss": cp_loss,
                    "category": category
                })

                # Accumulate accuracy points
                accuracy_key = category if category in Config.ACCURACY_POINTS else "Excellent"
                points = Config.ACCURACY_POINTS[accuracy_key]
                
                if is_white_move:
                    white_points += points
                    white_moves += 1
                else:
                    black_points += points
                    black_moves += 1

                ply_number += 1
                node = next_node
                
            # Calculate final accuracy percentages
            white_accuracy = round((white_points / white_moves) * 100, 2) if white_moves else 0.0
            black_accuracy = round((black_points / black_moves) * 100, 2) if black_moves else 0.0

            return results, white_accuracy, black_accuracy

    except Exception as e:
        # Catch any engine-related errors (crashed, connection lost, etc.)
        raise Exception(f"Stockfish Analysis Error: {e}")


def parse_chess_input(input_data: str) -> Tuple[chess.pgn.Game | None, Dict[str, Any], str | None]:
    """Helper function to parse PGN, FEN, or SAN moves."""
    
    pgn_io = io.StringIO(input_data)
    game = chess.pgn.read_game(pgn_io)
    game_metadata = {}
    
    # Case 1: PGN successfully parsed
    if game:
        game_metadata = dict(game.headers)
        return game, game_metadata, None

    # Reset stream and check other formats
    pgn_io.seek(0)
    
    # Case 2: Try to read as FEN (simple check for slashes and spaces)
    if "/" in input_data and " " in input_data and len(input_data.split()) >= 4:
        try:
            board = chess.Board(input_data)
            game = chess.pgn.Game()
            game.setup(board)
            return game, {"Format": "FEN Position"}, "Valid FEN received, but no moves to analyze."
        except ValueError:
            pass # Not a valid FEN, continue to SAN

    # Case 3: Try to read as raw SAN moves (e.g., e4 e5 Nf3 Nc6)
    board = chess.Board()
    game = chess.pgn.Game()
    node = game
    initial_move_count = len(list(board.move_stack))

    # Process tokens (skip move numbers and comments)
    for tok in input_data.replace("\n", " ").split():
        if tok.endswith(".") or tok.startswith("{") or tok.startswith("["):
            continue
        try:
            move = board.parse_san(tok)
            board.push(move)
            node = node.add_variation(move)
        except ValueError:
            # Skip invalid tokens
            continue
        except Exception:
            # Stop if a serious parsing error occurs mid-sequence
            break
    
    if len(list(board.move_stack)) > initial_move_count:
        game_metadata = {"Format": "Raw SAN Moves", "Moves": len(list(board.move_stack))}
        return game, game_metadata, None
    
    # Case 4: Failed to parse anything
    return None, {}, "Could not parse input as a valid PGN, FEN, or sequence of moves."


@app.route("/", methods=["GET", "POST"])
def index():
    analysis = None
    error = None
    input_data = ""
    white_accuracy = None
    black_accuracy = None
    game_metadata = {}

    if not STOCKFISH_INITIALIZED:
        error = "Critical: Stockfish engine is not available. Check the server logs for setup instructions."
        # Render page with error, preventing analysis attempt
        return render_template("index.html", error=error, analysis_depth=Config.ANALYSIS_DEPTH)


    if request.method == "POST":
        input_data = request.form.get("chess_input", "").strip()
        
        if not input_data:
            error = "Please paste a PGN, FEN, or sequence of SAN moves."
            return render_template("index.html", error=error, input_data=input_data, analysis_depth=Config.ANALYSIS_DEPTH)
        
        # **REFINEMENT 2: Separate input parsing logic**
        game, game_metadata, parse_error = parse_chess_input(input_data)

        if parse_error:
            # This handles both parsing errors and FENs with no moves
            error = parse_error
        
        # Proceed to analysis only if a valid game object was created and there are moves to analyze
        if game and list(game.mainline_moves()) and not error:
            try:
                analysis, white_accuracy, black_accuracy = analyze_moves_from_game(game)
            except FileNotFoundError as fe:
                # Should not happen if STOCKFISH_INITIALIZED check is correct, but safe to include
                error = str(fe)
            except Exception as e:
                error = f"Analysis Failed: {e}"
                analysis = None
        
    return render_template("index.html",
                           analysis=analysis,
                           white_accuracy=white_accuracy,
                           black_accuracy=black_accuracy,
                           game_metadata=game_metadata,
                           error=error,
                           input_data=input_data,
                           analysis_depth=Config.ANALYSIS_DEPTH,
                           stockfish_path_used=Config.STOCKFISH_PATH)


if __name__ == "__main__":
    # Ensure all required libraries are installed
    try:
        import flask
        import chess
        import chess.engine
    except ImportError as e:
        print(f"Error: Missing required library: {e}", file=sys.stderr)
        print("Please install required packages: pip install Flask python-chess", file=sys.stderr)
        sys.exit(1)
        
    if not STOCKFISH_INITIALIZED:
        # If the check failed, exit gracefully after printing instructions
        sys.exit(1)

    print("🚀 Chess Reviewer Running. Visit http://127.0.0.1:5000/")
    print(f"Using Stockfish at: {Config.STOCKFISH_PATH} (Depth: {Config.ANALYSIS_DEPTH})")
    app.run(host="0.0.0.0", port=5000, debug=True)